"""Publishing and Git account form submissions after panel dispatch and CSRF checks."""

from __future__ import annotations

import http.client
import os
import subprocess
import urllib.parse
from http import HTTPStatus
from typing import TYPE_CHECKING

from common.service_tools.web_panel_agents import render_agents
from lib.agent.git_settings import GitSettingsError
from common.service_tools.web_panel_credentials import (
    GITHUB_CANCEL_ACTION,
    GITHUB_CHECK_ACTION,
    GITHUB_LOGIN_ACTION,
    render_credentials,
)
from common.service_tools.web_panel_publishing import (
    FIELDS as PUBLISHING_FIELDS,
    STEAM_LOOKUPS,
    publishing_save_feedback,
    publishing_action,
    render_publishing,
)
from common.service_tools import web_panel_publishing_import as publishing_import
from common.service_tools import web_panel_publishing_releases as publishing_releases
from common.service_tools import web_panel_publishing_rollouts as publishing_rollouts
from common.service_tools import web_panel_publishing_navigation as publishing_navigation
from lib.publishing.rollouts import MAX_ITCH_CHANNELS, RolloutError, rollout_details
from lib.publishing.preparation import ReleaseTrackChanged
from lib.publishing.runners import FIELDS as RUNNER_FIELDS, RunnerError
from lib.publishing.github import GitHubSignInRequired
from lib.diagnostic_redaction import redact_diagnostic_text
from lib.publishing.steam import BetaReviewExpired
from lib.publishing.store import PublishingBusy, identifier
from lib.publishing.storage_plan import StoragePlanError
from common.service_tools.web_panel_styles import PAGE_STYLE

if TYPE_CHECKING:
    from common.service_tools.web_panel_service import WebPanelHandler


def open_itch_editor(handler: WebPanelHandler, query: str) -> None:
    from lib.publishing.browser_play import editor_url

    if not handler._require_https_operator() or not handler._secure_publishing_discovery():
        return
    if not handler.state.status.requests.acquire(blocking=False):
        handler._send(HTTPStatus.SERVICE_UNAVAILABLE, "The panel is busy. Try again shortly.\n", "text/plain")
        return
    try:
        fields = urllib.parse.parse_qs(query, strict_parsing=True, max_num_fields=1)
        location = editor_url(handler.state.publishing, identifier(fields["run"][0]))
    except (KeyError, ValueError):
        handler._send(HTTPStatus.BAD_REQUEST, "Choose a browser upload from Publish history.\n", "text/plain")
        return
    except (OSError, RuntimeError):
        handler._send(HTTPStatus.SERVICE_UNAVAILABLE, "Could not open the itch.io editor. Try again shortly.\n", "text/plain")
        return
    finally:
        handler.state.status.requests.release()
    handler._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": location})


def handle_publishing_import(handler: WebPanelHandler, values: dict[str, list[str]]) -> None:
    if not handler._secure_publishing_discovery():
        return
    if set(values) - {"csrf", *publishing_import.FIELDS} or any(len(entries) != 1 for entries in values.values()):
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid publishing import form\n", "text/plain")
        return
    if not handler.state.status.requests.acquire(blocking=False):
        handler._send(HTTPStatus.SERVICE_UNAVAILABLE, "The panel is busy. Try this request again.\n", "text/plain")
        return
    try:
        content, saved = publishing_import.import_action(
            handler.state, {key: entries[0] for key, entries in values.items() if key != "csrf"},
        )
    except ValueError:
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid publishing import settings\n", "text/plain")
        return
    finally:
        handler.state.status.requests.release()
    if saved:
        handler._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": publishing_navigation.record_href("project-" + saved)})
        return
    handler._send(HTTPStatus.OK, publishing_import.render_import(handler.state, PAGE_STYLE, content), "text/html")


def handle_project_form(handler: WebPanelHandler, values: dict[str, list[str]], page) -> None:
    if set(values) - {"csrf", *page.FIELDS} or any(len(entries) != 1 for entries in values.values()):
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid publishing project form\n", "text/plain")
        return
    if not handler.state.status.requests.acquire(blocking=False):
        handler._send(HTTPStatus.SERVICE_UNAVAILABLE, "The panel is busy. Try this request again.\n", "text/plain")
        return
    try:
        body, location = page.action(handler.state, PAGE_STYLE,
                                     {key: entries[0] for key, entries in values.items() if key != "csrf"})
    except (KeyError, OSError, RuntimeError, ValueError):
        handler._send(HTTPStatus.UNPROCESSABLE_ENTITY, "Open the project from Publishing and try again.\n", "text/plain")
        return
    finally:
        handler.state.status.requests.release()
    if location:
        handler._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": location})
    else:
        handler._send(HTTPStatus.OK, body, "text/html")


_ACCOUNT_ERRORS = {
    "itch-key": "Could not verify and save the itch.io key. Check the key and VM connection to itch.io, and wait for any active Butler operation to finish before retrying.",
    "steam-api": "Could not save the Steamworks key. Check the key format and wait for any active Steam operation to finish.",
    "login": "Could not start sign-in. Check the account details and wait for any active storefront operation to finish.",
    "login-input": "Could not submit the sign-in response. Check the active prompt and try again.",
    "login-cancel": "Could not cancel sign-in. Check whether the sign-in has already finished.",
    "logout": "Could not remove the saved session. Type remove to confirm and wait for any active storefront operation to finish.",
}


def handle_publishing_action(handler: WebPanelHandler, path: str, values: dict[str, list[str]]) -> None:
    if (os.geteuid() == 0 or not handler.state.credential_transport_available()
            or handler.headers.get_all("X-Forwarded-Proto") != ["https"]
            or handler.headers.get_all("X-Basaltwater-User") != [handler.state.manifest["username"]]):
        handler._send(HTTPStatus.FORBIDDEN, "Authenticated HTTPS panel required for publishing changes\n", "text/plain")
        return
    action = path.rsplit("/", 1)[-1]
    if action == "artifact-remove" and "artifact" in values:
        try:
            values = {**values, "artifact": [" ".join(identifier(key) for key in values["artifact"])]}
        except ValueError:
            handler._send(HTTPStatus.BAD_REQUEST, "Invalid build selection\n", "text/plain")
            return
    if action in {"track-save", "track-itch"} and "itch" in values:
        channels = values["itch"]
        try:
            # The itch.io setup form covers the full game and the demo together.
            if len(channels) > MAX_ITCH_CHANNELS * (2 if action == "track-itch" else 1):
                raise ValueError("Too many channels")
            itch = " ".join(identifier(channel) for channel in channels)
        except ValueError:
            handler._send(HTTPStatus.BAD_REQUEST, "Choose valid itch.io channels\n", "text/plain")
            return
        values = {**values, "itch": [itch]}
    dynamic_prefix = {"prepare-depots": "depot_", "rollout-start": "archive."}.get(action)
    fields = {key for key in values if not dynamic_prefix or not key.startswith(dynamic_prefix)}
    if fields - {"csrf", *PUBLISHING_FIELDS[action]} or any(len(entries) != 1 for entries in values.values()):
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid publishing action\n", "text/plain")
        return
    steam_lookup = action in STEAM_LOOKUPS
    picked_release = action == "prepare-depots" or action == "prepare" and "archive" in values
    remember_lookup = action == "rollout-start" and values.get("remember") == ["yes"]
    testing_lookup = action == "track-testing" and "lookup" in values
    bounded = (steam_lookup or remember_lookup or testing_lookup or action in RUNNER_FIELDS
               or action in {"play-build", "stop-playtest"})
    if bounded and not handler.state.status.requests.acquire(blocking=False):
        handler._send(HTTPStatus.SERVICE_UNAVAILABLE, "The panel is busy. Try this request again.\n", "text/plain")
        return
    submitted_run = submitted_release = ""
    try:
        if steam_lookup and "run" in values:
            submitted_run = identifier(values["run"][0])
        if action == "steam-beta-check" and "release" in values:
            submitted_release = identifier(values["release"][0])
        result = publishing_action(handler.state, action, {key: entries[0] for key, entries in values.items() if key != "csrf"})
    except (KeyError, OSError, RuntimeError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        if action == "rollout-start" and "track" in values:
            version = values.get("version", [""])[0]
            picker = "source_revision" in values
            message = str(exc) if isinstance(exc, RolloutError) else "Could not start preparation. Check the saved destinations and try again."
            archives = {key: entry[0] for key, entry in values.items() if key.startswith("archive.")}
            retry_lookup = bool(archives) and not remember_lookup and handler.state.status.requests.acquire(blocking=False)
            try:
                body = publishing_rollouts.render_track_releases(
                    handler.state, PAGE_STYLE, values["track"][0], error=message,
                    tag=version if picker else "", retry_version=None if picker else version,
                    submitted=archives if remember_lookup or retry_lookup else None, remember=remember_lookup,
                )
            except (OSError, RuntimeError, ValueError):
                pass
            else:
                handler._send(HTTPStatus.UNPROCESSABLE_ENTITY, body, "text/html")
                return
            finally:
                if retry_lookup:
                    handler.state.status.requests.release()
        if action.startswith("rollout-") and "rollout" in values:
            try:
                details = rollout_details(handler.state.publishing, values["rollout"][0])
            except (OSError, RuntimeError, ValueError):
                pass
            else:
                message = str(exc) if isinstance(exc, RolloutError) else "Could not complete the rollout action. Review the destinations and try again."
                body = publishing_rollouts.render_rollout(handler.state, PAGE_STYLE, details, secure=True, error=message)
                handler._send(HTTPStatus.UNPROCESSABLE_ENTITY, body, "text/html")
                return
        if action in {"artifact-remove", "storage-remove"}:
            feedback = {"view": "storage", "error": str(exc) if isinstance(exc, StoragePlanError)
                        else "Could not complete cleanup. Review the current selection and try again."}
        elif action in RUNNER_FIELDS:
            message = "Check the private repository, runner access and workflow filename, then refresh runners."
            if isinstance(exc, (RunnerError, GitHubSignInRequired)):
                message = str(exc)
            elif isinstance(exc, PublishingBusy):
                message = "Another runner request is in progress. Refresh the page before trying again."
            draft = {key: redact_diagnostic_text(values[key][0][:128]) for key in ("version", "workflow", "choice") if key in values}
            feedback = {"view": "runners", "group_id": values.get("group", [""])[0], "error": message,
                        "settings_draft": {**draft, "action": action}}
        elif action in {"group-save", "track-save", "track-testing", "track-itch", "draft", "writing-task"} or (
                action == "project" and values.get("provider", [""])[0] in {"steamcmd", "butler"}):
            fields = {key: entry[0] for key, entry in values.items() if key != "csrf"}
            feedback = publishing_save_feedback(action, fields, exc)
        elif action in {"group-archive", "group-restore", "group-remove", "group-releases"}:
            feedback = {"view": "project-settings", "group_id": values.get("group", [""])[0],
                        "error": str(exc) if isinstance(exc, RolloutError) else "Reopen project settings and try again."}
        elif action in _ACCOUNT_ERRORS:
            provider = values.get("provider", [""])[0]
            account_action = action + "-" + provider if provider in {"steamcmd", "butler"} else action
            feedback = {"error": _ACCOUNT_ERRORS[action], "account_action": account_action}
        elif steam_lookup:
            feedback = {"error": "Could not check Steamworks. Verify the publisher key has access to this AppID, check the destination and wait for any active Steam operation to finish. Steamworks Builds & Betas is available from Publish history.",
                        "run_id": submitted_run, "open_release_id": submitted_release}
        elif isinstance(exc, ReleaseTrackChanged):
            feedback = {"error": str(exc)}
        elif picked_release:
            feedback = {"error": "Could not queue the selected GitHub archive. Check whether a preparation is already in progress or the destination changed, then browse releases again."}
            if values.get("remember", [""])[0]:
                feedback["error"] = ("Could not save the archive selection and queue preparation. Check for an active preparation, "
                                     "then browse releases again. Use a distinct filename per depot or prepare the selection once.")
            try:
                body = publishing_releases.render_releases(handler.state, PAGE_STYLE, values["project"][0],
                    tag=values.get("tag", [""])[0], track_id=values.get("track", [""])[0], error=feedback["error"])
            except (KeyError, OSError, RuntimeError, ValueError):
                pass
            else:
                handler._send(HTTPStatus.UNPROCESSABLE_ENTITY, body, "text/html")
                return
        elif action in {"play-build", "stop-playtest"}:
            feedback = {"view": "builds",
                        "error": "Could not change the playtest. Check the files, itch.io size limits, free space and the VM’s "
                                 "managed HTTPS gateway. Stop any previous playtest before starting another."}
        elif action == "prepare":
            feedback = {"error": "Could not start preparation. Check the build source and wait for any active preparation to finish."}
        elif action in {"schedule", "job-edit"}:
            feedback = {"error": "Could not save the schedule. Enter a whole number from 5 to 43,200 minutes and check the current schedule and build source."}
        elif action == "prepare-retry":
            feedback = {"error": "Could not retry the selected archive. Wait for any active preparation to finish. If the destination changed, browse its releases again."}
        elif isinstance(exc, BetaReviewExpired):
            feedback = {"beta_review_error": values["release"][0]}
        elif isinstance(exc, RolloutError):
            feedback = {"error": str(exc)}
        elif isinstance(exc, PublishingBusy) and action in {"reconcile", "release-confirm", "itch-allow-retry"}:
            body = render_publishing(handler.state, PAGE_STYLE,
                error="Wait for the active storefront operation to finish. Check the storefront again before recording the outcome.",
                run_id=values.get("run", [""])[0], view="releases" if action == "release-confirm" else "history")
            handler._send(HTTPStatus.CONFLICT, body, "text/html")
            return
        else:
            feedback = {"error": "The publishing action could not complete. Check the selected project's configuration, review status, time window and saved operation history. Authentication inputs are never echoed; re-enter them to retry."}
        if set(feedback) == {"error"}:
            for field, screen in (("preparation", "preparation"), ("artifact", "build"), ("run", "run"),
                                  ("release", "release"), ("track", "publishing-track"),
                                  ("group", "publishing-project"), ("id", "destination-settings"),
                                  ("job", "job"), ("draft", "draft"), ("project", "project")):
                if field in values and values[field][0]:
                    try:
                        key = identifier(values[field][0])
                        where = publishing_navigation.record_href(screen + "-" + key)
                        feedback.update(publishing_navigation.parse_query(urllib.parse.urlsplit(where).query))
                        if action == "schedule":
                            feedback["settings_draft"] = {"source": values.get("source", [""])[0]}
                        if field == "release":
                            feedback["open_release_id"] = key
                    except ValueError:
                        pass
                    break
        handler._send(HTTPStatus.UNPROCESSABLE_ENTITY, render_publishing(handler.state, PAGE_STYLE, **feedback), "text/html")
        return
    finally:
        if bounded:
            handler.state.status.requests.release()
    if result and "storage_selection" in result:
        handler._send(HTTPStatus.OK, render_publishing(handler.state, PAGE_STYLE, view="storage", **result), "text/html")
        return
    if result and "testing_choices" in result:
        handler._send(HTTPStatus.OK, render_publishing(handler.state, PAGE_STYLE, view="project", group_id=result["group"],
                                                       settings_draft=result["testing_choices"]), "text/html")
        return
    if action in {"writing-task", "export"}:
        if action == "writing-task":
            handler._send(HTTPStatus.OK, render_agents(handler.state, PAGE_STYLE, {}, submitted=result, prepared=True), "text/html")
        else:
            handler._send_json(HTTPStatus.OK, result)
        return
    handler.send_response(HTTPStatus.SEE_OTHER)
    if result is not None and "runners" in result:
        anchor = "build-requests" if action in {"runner-build", "runner-check", "runner-release", "runner-cancel"} else ""
        location = publishing_navigation.href("runners", group=result["runners"], anchor=anchor)
    elif result is not None and "workspace" in result:
        from common.service_tools.web_panel_publishing_workflow import href

        location = href(result["group"], result["workspace"])
    elif result is not None and "rollout" in result:
        location = publishing_rollouts.rollout_href(result["rollout"])
    elif result is not None and "picker" in result:
        from common.service_tools.web_panel_publishing_workflow import href

        location = href(result["picker"], tag=result["tag"], scope=result["scope"])
    elif result is not None and "fragment" in result:
        location = publishing_navigation.record_href(result["fragment"])
    elif result is not None:
        run_id = result["run"]
        location = publishing_navigation.record_href("run-" + run_id)
    elif action in _ACCOUNT_ERRORS:
        location = publishing_navigation.href("accounts")
    elif action in {"itch-preview", "steam-preview"}:
        location = publishing_navigation.record_href("build-" + values["artifact"][0])
    else:
        location = "/publishing"
    handler.send_header("Location", location)
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()


def handle_publishing_lookup(handler: WebPanelHandler, path: str, values: dict[str, list[str]]) -> None:
    if not handler._secure_publishing_discovery():
        return
    catalog = path == "/actions/publishing/steam-catalog"
    browse = path == publishing_releases.ACTION
    track_browse = path == publishing_rollouts.RELEASES_ACTION
    fields = {"csrf"} if catalog else {"csrf", "track" if track_browse else "project"}
    allowed = fields | ({"tag", "track"} if browse else {"tag", "recheck"} if track_browse else set())
    if (not fields <= set(values) <= allowed or any(len(entries) != 1 for entries in values.values())
            or ("recheck" in values and (values["recheck"] != ["yes"] or not values.get("tag", [""])[0].strip()))):
        handler._send(HTTPStatus.BAD_REQUEST, "Choose a release track\n" if track_browse else "Choose a publishing destination\n", "text/plain")
        return
    if not handler.state.status.requests.acquire(blocking=False):
        handler._send(HTTPStatus.SERVICE_UNAVAILABLE, "The panel is busy. Try this request again.\n", "text/plain")
        return
    try:
        if catalog:
            from lib.publishing.steam import partner_apps

            if "steamcmd" not in handler.state.features().tools:
                raise ValueError("SteamCMD is not installed.")
            apps = partner_apps(handler.state.publishing)
            error = "" if apps else "Steamworks returned no apps for this publisher key."
            page = render_publishing(handler.state, PAGE_STYLE, view="new-destination", storefront="steamcmd", steam_catalog=apps, error=error)
        elif browse:
            page = publishing_releases.render_releases(handler.state, PAGE_STYLE, values["project"][0],
                                                       tag=values.get("tag", [""])[0],
                                                       track_id=identifier(values["track"][0]) if "track" in values else "")
        elif track_browse:
            page = publishing_rollouts.render_track_releases(handler.state, PAGE_STYLE, values["track"][0],
                                                             tag=values.get("tag", [""])[0].strip(), recheck="recheck" in values)
        else:
            page = publishing_releases.render_itch_channels(handler.state, PAGE_STYLE, values["project"][0])
    except (KeyError, OSError, RuntimeError, ValueError, http.client.HTTPException) as exc:
        message = ("Could not list Steam apps. Check the saved Steamworks publisher key in Accounts." if catalog
                   else str(exc) if isinstance(exc, (ReleaseTrackChanged, RolloutError))
                   else "Could not load the release track. Return to Projects and try again." if track_browse
                   else "Could not load the publishing destination. Return to Projects and try again.")
        handler._send(HTTPStatus.UNPROCESSABLE_ENTITY, render_publishing(handler.state, PAGE_STYLE, error=message), "text/html")
        return
    finally:
        handler.state.status.requests.release()
    handler._send(HTTPStatus.OK, page, "text/html")


def handle_credential_action(handler: WebPanelHandler, path: str, values: dict[str, list[str]]) -> None:
    if path in {GITHUB_LOGIN_ACTION, GITHUB_CANCEL_ACTION, GITHUB_CHECK_ACTION}:
        if not handler._require_https_operator():
            return
        if set(values) != {"csrf"} or len(values["csrf"]) != 1:
            handler._send(HTTPStatus.BAD_REQUEST, "Invalid GitHub sign-in action\n", "text/plain")
            return
        try:
            if path == GITHUB_LOGIN_ACTION:
                handler.state.git_settings.start_github_login()
            elif path == GITHUB_CHECK_ACTION:
                handler.state.git_settings.check_github_login()
            elif handler.state.git_settings.available():
                handler.state.git_settings.github_login.cancel()
        except GitSettingsError as exc:
            error = str(exc)
        except (OSError, RuntimeError, ValueError):
            error = "Check that GitHub CLI (gh) is installed and runnable by the setup account."
        else:
            handler._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": "/credentials#github-token"})
            return
        heading = {
            GITHUB_LOGIN_ACTION: "Could not start GitHub sign-in",
            GITHUB_CANCEL_ACTION: "Could not cancel GitHub sign-in",
            GITHUB_CHECK_ACTION: "Could not check GitHub access",
        }[path]
        page = render_credentials(handler.state, PAGE_STYLE, {}, github_sign_in=True, error=error, error_heading=heading)
        handler._send(HTTPStatus.UNPROCESSABLE_ENTITY, page, "text/html")
        return
    action = path.rsplit("/", 1)[-1]
    fields = {"identity": {"csrf", "name", "email"}, "github": {"csrf", "token"}, "github-remove": {"csrf", "confirmation"}}
    if set(values) != fields[action] or any(len(entries) != 1 for entries in values.values()):
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid account settings action\n", "text/plain")
        return
    if action != "identity" and (
        not handler.state.credential_transport_available() or handler.headers.get("X-Forwarded-Proto", "").lower() != "https"
    ):
        handler._send(HTTPStatus.FORBIDDEN, "Secure transport required for credential changes\n", "text/plain")
        return
    try:
        if action == "identity":
            handler.state.git_settings.set_identity(values["name"][0], values["email"][0])
        elif action == "github":
            if len(values["token"][0]) > 8192:
                raise ValueError("GitHub token exceeds the size limit")
            handler.state.git_settings.set_github_token(values["token"][0])
        else:
            if values["confirmation"] != ["remove"]:
                raise ValueError("Confirm removal of the stored entry")
            handler.state.git_settings.remove_github_token()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        # Submitted secrets and command output must never reach a response.
        errors = {
            "identity": "Check the name for angle brackets or extra spaces and enter a valid email address. If both look right, check Git and account file permissions, then retry.",
            "github": "Use a non-empty single-line token. Check Git/GitHub CLI installation and account file permissions. Existing tokens are never shown; re-enter a token to retry.",
            "github-remove": "Confirm removal and check credential file ownership, mode 0600, and symlinks, then retry.",
        }
        handler._send(HTTPStatus.UNPROCESSABLE_ENTITY, render_credentials(
            handler.state, PAGE_STYLE, {}, error=errors[action], github_sign_in=handler._https_operator(),
            identity_draft=(values["name"][0], values["email"][0]) if action == "identity" else None,
            failed_token_action=action if action != "identity" else "",
            error_heading="Could not save commit identity" if action == "identity" else "Settings could not be saved"), "text/html")
        return
    handler.send_response(HTTPStatus.SEE_OTHER)
    handler.send_header("Location", "/credentials?saved=" + {"identity": "identity", "github": "github", "github-remove": "removed"}[action])
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
