"""Read Steamworks branch state and promote explicitly approved beta builds."""

from __future__ import annotations

import http.client
import json
import os
import re
import urllib.parse

from lib.atomic_io import write_text_atomic
from lib.publishing.workflow import Publishing, project_build_config, project_revision, target
from lib.publishing.archive import archive_backed
from lib.publishing.branches import valid_branch
from lib.publishing.store import digest, file_lock, now, private_directory, private_file, safe_text

MAX_RESPONSE = 1024 * 1024
BETA_REVIEW_SECONDS = 300
STEAM_ERRORS = (OSError, RuntimeError, ValueError, http.client.HTTPException)


class PreviousBuildMismatch(ValueError):
    """The previous-release branch does not hold the build that Default is about to replace."""


class SteamRefused(RuntimeError):
    """Steam answered that it will not make this change. The message is fixed text for the operator."""


class BetaReviewExpired(ValueError):
    """The operator needs a fresh observation before approving the beta."""


def beta_branch(value: str) -> str:
    if not valid_branch(value) or value.lower() in {"public", "default"}:
        raise ValueError("Automatic promotion requires an explicit non-default beta branch")
    return value


def set_api_key_from_panel(publishing: Publishing, value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Fa-f0-9]{32}", value):
        raise ValueError("Invalid Steam publisher API key")
    with file_lock(private_directory(publishing.store.root) / "steamcmd.lock"):
        path = publishing.store.root / "steam-api.key"
        private_file(path)
        write_text_atomic(str(path), value, mode=0o600)


def _api_key(publishing: Publishing) -> str:
    path = private_directory(publishing.store.root) / "steam-api.key"
    private_file(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        key = source.read(33)
    if not re.fullmatch(rb"[A-Fa-f0-9]{32}", key):
        raise ValueError("Steam publisher API key is unavailable")
    return key.decode("ascii")


def api_key_saved(publishing: Publishing) -> bool:
    try:
        return bool(_api_key(publishing))
    except (OSError, ValueError):
        return False


def request(publishing: Publishing, method: str, fields: dict, *, mutate: bool = False) -> dict:
    catalog = method == "GetPartnerAppListForWebAPIKey"
    allowed = {"GetAppBetas", "GetAppBuilds", "SetAppBuildLive", "GetPartnerAppListForWebAPIKey"}
    if method not in allowed:
        raise ValueError("Unsupported Steam operation")
    if mutate != (method == "SetAppBuildLive"):
        raise ValueError("Invalid Steam request mode")
    allowed_fields = {"appid", "buildid", "betakey"} if mutate else {"appid", "count"} if method == "GetAppBuilds" else {"appid"}
    if (catalog and fields) or (not catalog and (set(fields) - allowed_fields or "appid" not in fields)):
        raise ValueError("Unsupported Steam request fields")
    for name in ("appid", "buildid", "count"):
        if name in fields:
            target(str(fields[name]), "steamcmd")
    if method == "SetAppBuildLive":
        beta_branch(fields.get("betakey"))
        if set(fields) != {"appid", "buildid", "betakey"}:
            raise ValueError("Steam promotion accepts only app, build and beta branch")
    headers = {"x-webapi-key": _api_key(publishing), "Cache-Control": "no-cache"}
    encoded = urllib.parse.urlencode(fields)
    endpoint = f"/ISteamApps/{method}/{'v2' if mutate or catalog else 'v1'}/"
    connection = http.client.HTTPSConnection("partner.steam-api.com", timeout=30 if mutate else 10)
    try:
        if mutate:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            connection.request("POST", endpoint, body=encoded, headers=headers)
        else:
            connection.request("GET", endpoint + ("?" + encoded if fields else ""), headers=headers)
        response = connection.getresponse()
        payload = response.read(MAX_RESPONSE + 1)
        # No redirects, response reflection, URL logging, or default confirmation.
        if mutate and response.status in {401, 403}:
            raise SteamRefused("Steam refused this API key. Its group needs this app and permission to change its builds.")
        if mutate and response.status == 201:
            raise SteamRefused("Steam is waiting for approval in the Steam Mobile app. Approve it there, then try again.")
        if response.status != 200 or len(payload) > MAX_RESPONSE:
            raise RuntimeError("Steam response unavailable; inspect the operation before retrying")
        value = json.loads(payload)
        if catalog and isinstance(value, dict) and isinstance(value.get("applist"), dict):
            return value["applist"]
        if not isinstance(value, dict) or not isinstance(value.get("response"), dict):
            raise ValueError("Unsupported Steam response schema")
        document = value["response"]
        if str(document.get("result", 1)) != "1" or document.get("success") is False:
            raise RuntimeError("Steam rejected the request")
        return document
    finally:
        connection.close()


def partner_apps(publishing: Publishing) -> list[tuple[str, str]]:
    document = request(publishing, "GetPartnerAppListForWebAPIKey", {})
    apps = document.get("apps")
    if isinstance(apps, dict):
        apps = apps.get("app", [])
    if not isinstance(apps, list) or len(apps) > 1000:
        raise ValueError("Unsupported Steamworks app list")
    choices = {}
    for app in apps:
        if not isinstance(app, dict):
            continue
        try:
            app_id = target(str(app.get("appid")), "steamcmd")
            name = safe_text(app.get("app_name"), limit=160)
            name.encode("utf-8")
        except ValueError:
            continue
        choices[app_id] = f"{name} · {app_id}"
    return sorted(choices.items(), key=lambda item: item[1].casefold())


def branches(response: dict) -> dict[str, dict]:
    values = response.get("betas")
    if not isinstance(values, (dict, list)) or len(values) > 1000:
        raise ValueError("Unsupported Steam branch response; use a Steamworks handoff")
    result = {}
    entries = values.items() if isinstance(values, dict) else ((None, value) for value in values)
    for key, value in entries:
        if not isinstance(value, dict):
            raise ValueError("Invalid Steam branch response")
        fields = {field.lower(): item for field, item in value.items()}
        name = fields.get("name", fields.get("betakey", key))
        build_id = str(fields.get("buildid", ""))
        if len(fields) != len(value) or not valid_branch(name) or name in result:
            raise ValueError("Invalid Steam branch observation")
        if (key is not None and key != name) or fields.get("betakey", name) != name:
            raise ValueError("Conflicting Steam branch identities")
        if build_id != "0":
            target(build_id, "steamcmd")
        if "isdefault" in fields and type(fields["isdefault"]) is not bool:
            raise ValueError("Unsupported Steam default-branch indicator")
        result[name] = {"build_id": build_id,
                        "default": name.lower() in {"public", "default"} or fields.get("isdefault") is True,
                        "password_required": fields.get("reqpassword") is True or str(fields.get("reqpassword")) == "1"}
    if "public" not in result:
        raise ValueError("Default branch identity cannot be verified; use Steamworks")
    return result


def app_branches(publishing: Publishing, app_id: str) -> dict[str, dict]:
    """Return a fresh, read-only inventory for a configured app."""
    return branches(request(publishing, "GetAppBetas", {"appid": target(app_id.strip(), "steamcmd")}))


def testing_branches(publishing: Publishing, app_id: str) -> list[tuple[str, str]]:
    """Offer only non-default branches, including password protection in the label."""
    choices = app_branches(publishing, app_id)
    return [(name, name + (" · password required" if details["password_required"] else ""))
            for name, details in sorted(choices.items()) if not details["default"]]


def verify_live_build(publishing: Publishing, app_id: str, branch: str, build_id: str) -> bool:
    """Check a switch against one read-only Steamworks response."""
    target(build_id, "steamcmd")
    name = "public" if branch == "default" else beta_branch(branch)
    selected = app_branches(publishing, app_id).get(name)
    return bool(selected and selected["default"] == (branch == "default") and selected["build_id"] == build_id)


def previous_build(publishing: Publishing, app_id: str, branch: str, build_id: str, replaced: str = "") -> str:
    """Return the earlier Default build that `branch` already keeps, or nothing when Default has no build yet.

    `replaced` names the build that was on Default, when the switch to `build_id` is already recorded.
    """
    target(build_id, "steamcmd")
    beta_branch(branch)
    observed = app_branches(publishing, app_id)
    live = observed["public"]["build_id"]
    kept = observed.get(branch, {}).get("build_id", "0")
    if live == "0":
        return ""
    if live == build_id and not replaced:
        # Default was switched first. Any other build on the branch is the only earlier one Steam reports.
        if kept in {"0", build_id}:
            raise PreviousBuildMismatch(f"Default already has the new build, but {branch} does not hold an earlier one.")
        return kept
    wanted = replaced or live
    if kept != wanted:
        holds = f"holds BuildID {kept}" if kept != "0" else "has no build" if branch in observed else "does not exist yet"
        default = f"This release replaced BuildID {wanted} on Default" if replaced else f"Default holds BuildID {wanted}"
        raise PreviousBuildMismatch(f"{default}, but {branch} {holds}. Set {branch} to {wanted} in Steamworks, then check again.")
    return kept


def _steam_upload(db, publishing: Publishing, run_id: str) -> tuple[dict, dict]:
    run = publishing.store.get(db, "runs", run_id)
    project = publishing.store.get(db, "projects", run["project"])
    if (project["provider"] != "steamcmd" or run["operation"] != "upload"
            or run["state"] not in {"uploaded", "operator-confirmed"} or not run.get("receipt")):
        raise ValueError("Select an identified uploaded Steam build")
    target(run["receipt"], "steamcmd")
    if project_build_config(run["project_config"]) != project_build_config(project):
        raise ValueError("Select an upload for the current destination configuration")
    return run, project


def refresh_branches(publishing: Publishing, run_id: str) -> None:
    with publishing.store.transaction() as db:
        _, project = _steam_upload(db, publishing, run_id)
    app_id = project["target"]
    observed = app_branches(publishing, app_id)
    with publishing.store.transaction() as db:
        run, current = _steam_upload(db, publishing, run_id)
        if current["target"] != app_id:
            raise ValueError("Steam destination changed during branch lookup")
        run["steam_branches"] = {"branches": observed, "checked_at": now()}
        publishing.store.put(db, "runs", run)


def observe(publishing: Publishing, project: dict, branch: str, build_id: str) -> dict:
    branch = beta_branch(branch)
    target(build_id, "steamcmd")
    builds = request(publishing, "GetAppBuilds", {"appid": project["target"], "count": 100}).get("builds")
    if not isinstance(builds, (dict, list)):
        raise ValueError("Unsupported Steam build history response")
    entries = builds.items() if isinstance(builds, dict) else ((None, item) for item in builds)
    if not any(isinstance(item, dict) and str(item.get("buildid", item.get("buildID", key))) == build_id for key, item in entries):
        raise ValueError("BuildID does not belong to this app's observed build history")
    selected = app_branches(publishing, project["target"]).get(branch)
    if not selected or selected["default"]:
        raise ValueError("Selected branch is unavailable or aliases the default branch")
    return {"previous_build": selected["build_id"], "observed_at": now(),
            "audience": "password-required" if selected["password_required"] else "unknown"}


def prepare_beta(publishing: Publishing, run_id: str, branch: str) -> dict:
    branch = beta_branch(branch)
    with publishing.store.transaction() as db:
        run, project = _steam_upload(db, publishing, run_id)
    with file_lock(private_directory(publishing.store.root) / "steamcmd.lock"):
        observation = observe(publishing, project, branch, run["receipt"])
        with publishing.store.transaction() as db:
            current_run, current = _steam_upload(db, publishing, run_id)
            if project_build_config(project) != project_build_config(current) or run["receipt"] != current_run["receipt"]:
                raise ValueError("Steam destination changed during promotion preparation")
            release = {"id": publishing.store.new_id(), "project": current["id"], "project_revision": project_revision(current),
                       "run": run_id, "build_id": current_run["receipt"], "branch": branch, "state": "prepared-beta", **observation,
                       "link": "https://partner.steamgames.com/apps/builds/" + current["target"], "created": now()}
            return publishing.store.put(db, "releases", release)


def queue_beta(publishing: Publishing, release_id: str, *, principal: str = "") -> dict:
    with publishing.store.transaction() as db:
        release = publishing.store.get(db, "releases", release_id)
        beta_branch(release["branch"])
        project = publishing.store.get(db, "projects", release["project"])
        if release["project_revision"] != project_revision(project):
            raise ValueError("Promotion preparation is stale; observe and prepare again")
        identity = digest({"release": release_id, "build": release["build_id"], "branch": release["branch"]})
        old = db.execute("SELECT run FROM dispatches WHERE identity=?", (identity,)).fetchone()
        if old:
            return publishing.store.get(db, "runs", old[0])
        if release["state"] != "prepared-beta":
            raise ValueError("Promotion preparation is stale; observe and prepare again")
        if now() - release["observed_at"] > BETA_REVIEW_SECONDS:
            raise BetaReviewExpired("The Steam beta review expired. Check the branch again and approve the new review.")
        if _unresolved_beta(db, project["target"], release["branch"]):
            raise ValueError("Reconcile the previous Steam promotion on this branch before approving another")
        uploaded = publishing.store.get(db, "runs", release["run"])
        run = {"id": publishing.store.new_id(), "project": project["id"], "project_config": project, "release": release_id,
               "identity": identity, "state": "queued", "created": now(), "job": "", "operation": "promote-beta",
               "artifact": uploaded["artifact"], "build_id": uploaded.get("build_id"),
               "artifact_digest": uploaded.get("artifact_digest"), "source": uploaded.get("source"),
               "branch": release["branch"]}
        if "github_provenance" in uploaded:
            run["github_provenance"] = uploaded["github_provenance"]
        if principal:
            run["approved_by"] = safe_text(principal, limit=80)
        db.execute("INSERT INTO dispatches VALUES(?,?)", (identity, run["id"]))
        release["state"] = "promotion-queued"
        publishing.store.put(db, "releases", release)
        return publishing.store.put(db, "runs", run)


def execute_beta(publishing: Publishing, run: dict) -> dict:
    """Called under the provider lease, with durable running intent already saved."""
    with publishing.store.transaction() as db:
        release = publishing.store.get(db, "releases", run["release"])
        project = publishing.store.get(db, "projects", release["project"])
        unresolved = _unresolved_beta(db, project["target"], release["branch"])
    branch = beta_branch(release["branch"])

    def preflight_failure(message: str) -> dict:
        return {"state": "preflight-failed", "message": message, "finished": now()}

    if unresolved:
        return preflight_failure("Reconcile the previous Steam promotion on this branch before approving another")
    try:
        observed = observe(publishing, project, branch, release["build_id"])
        if (observed["previous_build"] != release["previous_build"]
                or (release.get("audience") == "password-required" and observed["audience"] != "password-required")):
            return preflight_failure("Branch changed or preparation expired; prepare promotion again")
        with publishing.store.transaction() as db:
            uploaded = publishing.store.get(db, "runs", release["run"])
            artifact = publishing.store.get(db, "artifacts", uploaded["artifact"])
        # Archive uploads verified the exact ZIP and reviewed content before
        # dispatch. Beta promotion operates on the recorded Steam BuildID.
        if not archive_backed(artifact):
            publishing.verify_snapshot(artifact)
        with publishing.store.transaction() as db:
            cancelled = publishing.store.get(db, "runs", run["id"]).get("cancel_requested")
            if not cancelled:
                # Observations can take two network deadlines. Bind dispatch
                # to current local authority after those requests, rather than
                # carrying an earlier approval/configuration through them.
                artifact = publishing.store.get(db, "artifacts", uploaded["artifact"])
                current = publishing._valid_artifact(db, artifact)
                if (release["project_revision"] != project_revision(current)
                        or project_build_config(current) != project_build_config(project)
                        or now() - release["observed_at"] > BETA_REVIEW_SECONDS):
                    raise ValueError("Promotion preparation changed or expired")
        if cancelled:
            return preflight_failure("Cancelled before promotion dispatch")
    except STEAM_ERRORS:
        return preflight_failure("Cannot validate the beta destination; inspect Steamworks and prepare again")

    already_live = observed["previous_build"] == release["build_id"]
    if already_live:
        checked = {"at": observed["observed_at"], "build_id": release["build_id"]}
    else:
        try:
            request(publishing, "SetAppBuildLive", {"appid": project["target"], "buildid": release["build_id"], "betakey": branch}, mutate=True)
        except STEAM_ERRORS:
            # Steam may have accepted a request whose response was lost.
            pass
        try:
            checked = _live_beta(publishing, project["target"], branch)
        except STEAM_ERRORS:
            checked = {}
    verified = checked.get("build_id") == release["build_id"]
    message = "BuildID was already live on the approved beta" if already_live else "Beta branch promotion verified"
    return {"state": "promoted" if verified else "unknown", "receipt": release["build_id"], "finished": now(),
            "message": message if verified else "Check the live beta BuildID before trying another promotion",
            "live_check": checked}


def _live_beta(publishing: Publishing, app_id: str, branch: str) -> dict:
    selected = app_branches(publishing, app_id).get(beta_branch(branch))
    return {"at": now(), "build_id": selected["build_id"] if selected and not selected["default"] else ""}


def _unresolved_beta(db, app_id: str, branch: str) -> bool:
    return bool(db.execute("""
        SELECT 1 FROM records WHERE kind='runs'
        AND json_extract(document,'$.operation')='promote-beta'
        AND json_extract(document,'$.state')='unknown'
        AND json_extract(document,'$.project_config.target')=?
        AND json_extract(document,'$.branch')=? COLLATE NOCASE LIMIT 1
        """, (app_id, branch)).fetchone())


def check_unknown_beta(publishing: Publishing, release_id: str) -> None:
    """Reconcile a Steam beta using an exact readback and no provider writes."""
    with file_lock(private_directory(publishing.store.root) / "steamcmd.lock"):
        with publishing.store.transaction() as db:
            release = publishing.store.get(db, "releases", release_id)
            if release["state"] != "unknown":
                raise ValueError("Only unresolved beta promotions can be checked")
            branch = beta_branch(release["branch"])
            upload = publishing.store.get(db, "runs", release["run"])
            config = upload["project_config"]
            if config["provider"] != "steamcmd" or upload["operation"] != "upload" or upload.get("receipt") != release["build_id"]:
                raise ValueError("The original Steam BuildID is unavailable")
            row = db.execute("""
                SELECT id FROM records WHERE kind='runs'
                AND json_extract(document,'$.operation')='promote-beta'
                AND json_extract(document,'$.state')='unknown'
                AND json_extract(document,'$.release')=?
                """, (release_id,)).fetchone()
            if not row:
                raise ValueError("There is no unresolved Steam promotion for this release")
            run_id = row[0]
        checked = _live_beta(publishing, config["target"], branch)
        with publishing.store.transaction() as db:
            release = publishing.store.get(db, "releases", release_id)
            run = publishing.store.get(db, "runs", run_id)
            if release["state"] != "unknown" or run["state"] != "unknown":
                return  # An operator reconciled it while Steam was responding.
            release["live_check"] = checked
            if checked["build_id"] == release["build_id"]:
                release.update(state="verified", finished=checked["at"])
                run.update(state="promoted", receipt=release["build_id"], finished=checked["at"],
                           message="Live beta BuildID verified on Steam")
                publishing.store.put(db, "runs", run)
            publishing.store.put(db, "releases", release)
