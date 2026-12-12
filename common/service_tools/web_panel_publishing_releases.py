"""Choose a published GitHub archive for a saved publishing destination."""

from __future__ import annotations

import http.client
import subprocess
from urllib.parse import quote

from common.service_tools.web_panel_credentials import GITHUB_SIGN_IN_LINK
from common.service_tools.web_panel_publishing_components import (
    _disclose, _escape, _fact, _hidden, _input, _link, _panel, _publishing_form, _screen_intro, _select, _time,
)
from common.service_tools.web_panel_publishing_layout import render_screen
from common.service_tools.web_panel_publishing_navigation import href
from lib.publishing import project_revision, steam_depots
from lib.publishing_github import GitHubSignInRequired, ReleaseImportError, expand_asset_pattern, release_archive_choices, suggest_asset_pattern
from lib.publishing_itch import list_channels
from lib.publishing_platforms import suggest_itch_archive
from lib.publishing_preparation import require_single_itch_track
from lib.publishing_store import identifier, now

ACTION = "/actions/publishing/browse-releases"
ITCH_CHANNELS_ACTION = "/actions/publishing/itch-channels"


def archive_size_label(size: int) -> str:
    return f"{size / (1024 * 1024):,.1f} MiB" if size >= 1024 * 1024 else f"{size:,} bytes"


def github_release_error(error: ReleaseImportError, retry: str) -> str:
    content = '<p role="alert">' + _escape(str(error)) + '</p>'
    if isinstance(error, GitHubSignInRequired):
        content += '<p>' + GITHUB_SIGN_IN_LINK + ', then return here and try again.</p>'
    return '<aside class="status failed">' + content + retry + '</aside>'


def render_releases(state, page_style: str, project_id: str, *, tag: str = "", track_id: str = "", error: str = "") -> str:
    project_id = identifier(project_id)
    publishing = state.publishing
    with publishing.store.transaction() as db:
        project = publishing.store.get(db, "projects", project_id)
        revision = project_revision(project)
        if track_id:
            track = require_single_itch_track(publishing.store, db, track_id, project)
            group = publishing.store.get(db, "publishing_groups", track["group"])
    repository = project.get("github_repository")
    if not repository or project["provider"] not in state.features().tools:
        raise ValueError("Choose an installed publishing destination with a GitHub repository")
    title = track["name"] if track_id else project.get("title", project_id)
    context = project["target"]
    depots = steam_depots(project) if project.get("extra_depots") else []
    mappings = project.get("github_depot_assets", {})
    if project["provider"] == "steamcmd":
        context = "Steam AppID " + context + " · " + ("Depots " + ", ".join(depots) if depots else "Depot " + project["depot"])
    form = _publishing_form(state, True)
    project_field = _hidden("project", project_id) + (_hidden("track", track_id) if track_id else "")
    requested_tag = tag.strip()
    refresh = form("browse-releases", project_field, "Show recent releases" if requested_tag else "Refresh releases")
    retry = form("browse-releases", project_field + (_hidden("tag", requested_tag[:128]) if requested_tag else ""),
                 "Try again", style="primary")
    find_tag = form("browse-releases", project_field + _input("tag", "Release tag", requested_tag[:128], hint="For example, v1.2.3."),
                    "Find release by tag")
    back = _link("Back to release track", "project", track=track_id, anchor="publishing-track-" + track_id) if track_id else (
        _link("Back to destination", "destination", destination=project_id))
    content = _screen_intro(back, _escape(title), [])
    content += _panel("Upload destination", '<p><strong>' + _escape(context) + '</strong></p>'
                      '<p>' + ('Choose a different archive for each depot from one release in ' if depots else 'Choose an archive from ') +
                      '<a href="https://github.com/' + _escape(repository) + '/releases">' + _escape(repository) +
                      '</a>. You’ll review the prepared build before approving the upload.</p>')
    if track_id:
        from common.service_tools.web_panel_publishing_github import project_href

        if group.get("github_repository"):
            setup = project_href(group["id"], "butler", track_id)
            label = "add another channel to this track"
        else:
            setup = href("project-settings", group=group["id"])
            label = "link the repository in project settings and add more channels to this track"
        content += ('<p>Use one itch.io channel per platform. To ship several archives together, '
                    '<a href="' + _escape(setup) + '">' + label + '</a>.</p>')
    if error:
        content += '<p class="status failed" role="alert">' + _escape(error) + '</p>'
    load_failed = False
    try:
        releases = release_archive_choices(publishing.home, repository, private=project.get("github_private", False),
                                           preferred=project.get("github_asset", ""), depot_patterns=tuple(mappings.values()), tag=requested_tag)
    except ReleaseImportError as exc:
        load_failed = True
        content += github_release_error(exc, retry)
    except (OSError, RuntimeError, ValueError, http.client.HTTPException):
        load_failed = True
        content += github_release_error(ReleaseImportError("Could not list GitHub releases. Check the repository and the VM’s connection."), retry)
    else:
        releases = [release for release in releases if len(release["archives"]) >= len(depots)]
        releases.sort(key=lambda release: release["prerelease"] != bool(project.get("github_prerelease")))
        if not releases:
            missing = "This release does not contain " if requested_tag else "None of the recent releases contain "
            need = "enough eligible archives for these depots" if depots else "a supported ZIP or tar.gz with a SHA-256 digest"
            content += '<p class="empty">' + missing + need + '. Attach the build archive to a published GitHub release.</p>'
        for release in releases:
            tag = release["tag"]
            url = "https://github.com/" + repository + "/releases/tag/" + quote(tag, safe="")
            release_type = 'Prerelease' if release["prerelease"] else 'Stable release'
            options = [("", "Choose an archive")]
            archive_ids = {}
            patterns = []
            for archive in release["archives"]:
                source = archive["source"]
                name = source["asset"]
                size = source["size"]
                label = name + ' · ' + archive_size_label(size)
                if archive["preferred"]:
                    label += ' · Matches destination'
                if pattern := suggest_asset_pattern(name, tag):
                    patterns.append(pattern)
                archive_ids[name] = archive["pin"] + "|" + name
                options.append((archive_ids[name], label))
            fields = project_field + _hidden("tag", tag) + _hidden("revision", revision)
            if depots:
                fields += "".join(_select("depot_" + depot, "Archive for depot " + depot, options,
                                          selected=archive_ids.get(expand_asset_pattern(mappings.get(depot, ""), tag), ""))
                                  for depot in depots)
            else:
                pattern = project.get("github_asset", "")
                selected = archive_ids.get(expand_asset_pattern(pattern, tag), "") if pattern else ""
                if not pattern and not release["more_archives"]:
                    if project["provider"] == "butler":
                        suggestion = suggest_itch_archive(project["target"], list(archive_ids), edition="full")
                        selected = archive_ids.get(suggestion, "")
                    if len(archive_ids) == 1:
                        selected = next(iter(archive_ids.values()))
                fields += _select("archive", "Archive for " + tag, options, selected=selected)
            remember_options = [("exact", "Remember the exact filename" + ("s" if depots else ""))]
            if patterns:
                remember_options.append(("versioned", "Remember version patterns where available"))
            fields += _disclose(
                "Reuse this selection for future releases",
                _select("remember", "Future releases", remember_options, optional=True, empty_label="Use this selection once")
                + ('<p>Suggested filename patterns include <code>' + _escape(patterns[0]) + '</code>.</p>' if patterns else '')
                + '<p class="publishing-muted">Saving a new filename or pattern requires fresh reviews for this destination. '
                  'Resume any preparation schedule to use the new settings.</p>')
            content += ('<section class="publishing-card publishing-screen-card"><div class="publishing-heading"><h2><a href="' +
                        _escape(url) + '">' + _escape(tag) + '</a></h2><span class="publishing-muted">' + release_type + '</span></div>' +
                        form("prepare-depots" if depots else "prepare", fields,
                             "Prepare all selected depots" if depots else "Prepare build for review", style="primary"))
            if release["more_archives"]:
                content += form("browse-releases", project_field + _hidden("tag", tag), "Show all archives for " + tag)
            content += '</section>'
    content += _panel("Find a release by tag", find_tag + (refresh if not load_failed or requested_tag else ""))
    return render_screen(state, page_style, "Choose GitHub release", "project", content, steam="steamcmd" in state.features().tools)


def render_itch_channels(state, page_style: str, project_id: str) -> str:
    project_id = identifier(project_id)
    publishing = state.publishing
    with publishing.store.transaction() as db:
        project = publishing.store.get(db, "projects", project_id)
    if project["provider"] != "butler" or "butler" not in state.features().tools:
        raise ValueError("Choose an itch.io destination.")
    game, selected = project["target"].split(":")
    form = _publishing_form(state, True)
    content = '<p>' + _escape(game) + '</p>'
    try:
        channels = list_channels(publishing, game)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        content += '<p role="alert">Could not read channels. Check Butler and the account saved in ' + _link("Accounts", "accounts") + '.</p>'
    else:
        if channels is None:
            content += '<p>' + _link("Sign in to itch.io", "accounts") + ' to list channels, including private projects you can manage.</p>'
        elif not channels:
            content += '<p>Butler returned no channels.</p>'
        else:
            content += '<p>Checked ' + _time(now()) + '. Check player access separately on itch.io.</p>'
            for channel in sorted(channels, key=lambda item: (item["name"] != selected, item["name"])):
                content += '<section class="publishing-card"><h2>' + _escape(channel["name"]) + '</h2><dl class="publishing-facts">'
                for key, label in (("head", "Current build"), ("pending", "Pending build")):
                    build = channel.get(key)
                    detail = (" · ".join(filter(None, [build["version"], "BuildID " + str(build["id"]), build["state"]]))
                              if build else "None reported")
                    content += _fact(label, _escape(detail))
                content += '</dl></section>'
    content += form("itch-channels", _hidden("project", project_id), "Refresh channels")
    back = _screen_intro(_link("Back to destination", "destination", destination=project_id), "", [])
    return render_screen(state, page_style, "itch.io channels", "destination", back + content,
                              steam="steamcmd" in state.features().tools)
