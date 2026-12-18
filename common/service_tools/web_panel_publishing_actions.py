"""Validate publishing submissions and dispatch approved operations."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone

from lib.diagnostic_redaction import redact_diagnostic_text
from lib.publishing import DestinationExists, target
from lib.publishing_itch import allow_retry_from_panel, queue_check, queue_preview
from lib import publishing_runners
from lib.publishing_steam import check_unknown_beta, prepare_beta, queue_beta, refresh_branches, set_api_key_from_panel
from lib.publishing_steam_preview import queue_steam_preview
from lib.publishing_store import identifier
from lib.validators import validate_steam_account_name


FIELDS = {
    **publishing_runners.FIELDS,
    "storage-remove": {"selected", "revision", "confirmation"},
    "steam-branches": {"run"}, "steam-beta-check": {"release"},
    "steam-api": {"key"}, "beta-prepare": {"run", "branch"}, "beta-promote": {"release", "confirmation"}, "promote-itch": {"artifact", "destination"},
    "itch-key": {"api_key"}, "login": {"provider", "username"}, "login-input": {"id", "challenge", "response"},
    "login-cancel": {"id"}, "logout": {"provider", "confirmation"},
    "project": {"id", "repository", "provider", "target", "depot", "username", "record", "hidden", "build_root", "archive_root",
                "github_repository", "github_workflow", "github_asset", "github_private", "github_prerelease", "github_storage", "github_unwrap",
                "title", "gogs_repository", "extra_depots", "github_attest", "github_depot_assets", "create", "settings_revision"},
    "prepare": {"project", "tag", "asset", "latest", "archive", "revision", "remember", "track"},
    "prepare-depots": {"project", "tag", "revision", "remember"},
    "prepare-retry": {"preparation"},
    "upload": {"artifact", "confirmation"}, "artifact-review": {"artifact", "path", "draft"},
    "artifact-draft": {"artifact", "path"}, "artifact-restore": {"artifact"}, "artifact-remove": {"artifact"}, "cancel": {"run"},
    "reconcile": {"run", "outcome", "receipt"}, "itch-status": {"run"}, "itch-allow-retry": {"run", "observed_at"},
    "itch-preview": {"artifact"}, "steam-preview": {"artifact"},
    "itch-browser-play": {"run", "rollout", "confirmation"},
    "release": {"run", "branch"}, "release-confirm": {"release", "build_id"},
    "schedule": {"project", "interval", "source"}, "job": {"job", "action"}, "job-edit": {"job", "interval"}, "writing-task": {"project", "language", "source", "instructions"},
    "draft": {"project", "language", "title", "body", "source", "replaces", "release", "publish_at", "late_minutes"},
    "review": {"draft", "hash", "decision"}, "export": {"draft"}, "handoff": {"draft"}, "post-confirm": {"draft", "url", "confirmation"},
    "destination-archive": {"id", "revision"}, "destination-restore": {"id", "revision"},
    "destination-remove": {"id", "revision", "confirmation"},
    "group-releases": {"group", "revision", "mode"},
    "group-save": {"group", "title"}, "group-remove": {"group", "revision", "confirmation"},
    "group-archive": {"group", "revision"}, "group-restore": {"group", "revision"},
    "track-testing": {"group", "revision", "lookup", "itch_full", "itch_demo", "beta_full", "beta_demo", "tag", "scope"},
    "track-itch": {"group", "revision", "itch", "tag", "scope"},
    "track-save": {"group", "track", "revision", "name", "steam", "branch", "itch", "edition", "version_branch", "stable_line", "previous_branch"},
    "track-remove": {"track", "revision"}, "rollout-start": {"track", "revision", "version", "source_revision", "remember"},
    "rollout-retry": {"rollout", "destination"}, "rollout-approve": {"rollout", "revision", "confirmation"},
    "rollout-previous": {"rollout", "build_id", "first"},
    "rollout-steam": {"rollout", "build_id", "version_branch"}, "rollout-itch-check": {"rollout", "destination"},
    "rollout-restore": {"rollout", "artifact"}, "rollout-itch-allow-retry": {"rollout", "run", "observed_at"},
}
STEAM_LOOKUPS = frozenset({"steam-branches", "steam-beta-check", "beta-prepare"})
STEAM_API_ACTIONS = STEAM_LOOKUPS | {"steam-api", "beta-promote"}


def utc_instant(value: str) -> float:
    if not value:
        return 0
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("Publication time must include a UTC offset or Z")
    try:
        return instant.astimezone(timezone.utc).timestamp()
    except OverflowError as exc:
        raise ValueError("Publication time is out of range") from exc


def _destination_error(values: dict[str, str], exc: Exception, validate_source: Callable[[dict[str, str]], None]) -> str:
    from lib.publishing_project_import import DiscoveryError
    from lib.publishing_rollouts import RolloutError

    if isinstance(exc, (DestinationExists, DiscoveryError, RolloutError)):
        return str(exc)
    try:
        if values.get("id") or values.get("create") != "yes":
            identifier(values.get("id"))
    except ValueError:
        return "Use 1–80 letters, numbers, hyphens or underscores for the destination ID. Start with a letter or number."
    service = values["provider"]
    try:
        target(values.get("target", ""), service)
        if service == "steamcmd":
            target(values.get("depot", ""), service)
    except ValueError:
        return ("Enter the itch.io channel as owner/game:channel in lowercase." if service == "butler" else
                "Enter the numeric Steam AppID and DepotID shown in Steamworks.")
    if service == "steamcmd" and not validate_steam_account_name(values.get("username", "")):
        return "Enter the Steam account name using 2–64 letters, numbers or underscores."
    if isinstance(exc, ValueError):
        try:
            validate_source(values.copy())
        except DiscoveryError as error:
            return str(error)
    if values.get("extra_depots") or values.get("github_depot_assets"):
        return "Check the Steam depot IDs and GitHub build source. If you enter archive filenames, map each depot to a distinct file."
    return "Could not save the destination. Check the build source, repository settings and storefront details, then retry."


def _writing_feedback(action: str, values: dict[str, str]) -> dict:
    """Keep editable writing in the response only, excluding credentials and review fields."""
    draft = {key: redact_diagnostic_text(values[key]) for key in FIELDS[action].intersection(values)}
    if action == "writing-task":
        message = "Could not prepare the writing task. Check the local checkout, language and source revision."
    else:
        message = "Could not save the draft. Check the project language, source revision and handoff options."
        try:
            utc_instant(draft.get("publish_at", ""))
        except ValueError:
            message = "Enter a valid handoff time. Include a time zone, for example 2027-03-12T16:00:00Z, or leave the field blank."
    if any(value != values[key] for key, value in draft.items()):
        message += " Possible credentials were redacted. Check the text before submitting again."
    return {"error": message, "view": "writing", "settings_draft": {"action": action, **draft}}


def _settings_draft(action, values):
    draft = {}
    for key in FIELDS[action].intersection(values) - {"create", "provider", "github_private", "settings_revision"}:
        value = values[key]
        if (key in {"github_repository", "gogs_repository"} and any(c in value for c in "@?#%")
                or len(value) > 4096 or redact_diagnostic_text(value) != value):
            value = ""
        draft[key] = value
    if action == "track-testing":
        from lib.publishing_project_import import itch_game

        for key in ("itch_full", "itch_demo"):
            if draft.get(key):
                try:
                    draft[key] = itch_game(draft[key])
                except ValueError:
                    draft.pop(key)
    return draft


def save_feedback(action: str, values: dict[str, str], exc: Exception, validate_source: Callable[[dict[str, str]], None]) -> dict:
    """Redisplay editable fields only. A failed create must never turn into an edit."""
    from lib.publishing_rollouts import RolloutError

    if action in {"draft", "writing-task"}:
        return _writing_feedback(action, values)
    draft = _settings_draft(action, values)
    if action == "track-testing":
        message = str(exc) if isinstance(exc, RolloutError) else "Review the project and testing destinations and try again."
        return {"view": "project", "group_id": values.get("group", ""), "error": message,
                "settings_draft": {**draft, "action": action}}
    if action == "track-itch":
        message = str(exc) if isinstance(exc, RolloutError) else "Review the project’s itch.io channels and try again."
        return {"view": "project", "group_id": values.get("group", ""), "error": message, "settings_draft": {"action": action}}
    if action in {"group-save", "track-save"}:
        group, track = values.get("group", ""), values.get("track", "")
        view = "track-settings" if track else "project-settings" if group else "new-project"
        message = str(exc) if isinstance(exc, RolloutError) else "Could not save these settings. Check your entries and try again."
        return {"view": view, "group_id": group, "track_id": track, "error": message, "settings_draft": draft}
    creating = values.get("create") == "yes"
    for key in ("github_prerelease", "github_unwrap", "github_attest", "hidden"):
        draft[key] = values.get(key) == "yes"
    stale = isinstance(exc, DestinationExists) and not creating
    return {"error": _destination_error(values, exc, validate_source), "settings_draft": None if stale else draft,
            "storefront": values["provider"],
            "view": "new-destination" if creating else "destination-settings",
            "destination_id": "" if creating else values.get("id", "")}


def _testing_lookup(manager, values, tools, scope):
    from lib.publishing_project_import import list_itch_games
    from lib.publishing_release_workflow import testing_defaults, testing_revision
    from lib.publishing_rollouts import RolloutError
    from lib.publishing_steam import testing_branches

    with manager.store.transaction() as db:
        group = manager.store.get(db, "publishing_groups", values["group"])
        defaults = testing_defaults([track for track in manager.store.records(db, "publishing_tracks")
                                     if track["group"] == group["id"]], scope)
        projects = {item["id"]: item for item in manager.store.records(db, "projects")}
        if group.get("archived") or not defaults or testing_revision(group, defaults, projects) != values["revision"]:
            raise RolloutError("The project changed. Review the current tracks before adding Testing.")
    field = values["lookup"]
    if field == "itch" and "butler" in tools:
        games = list_itch_games(manager)
        choices = [(item["game"], item["title"]) for item in games]
    elif (field in {"beta_full", "beta_demo"} and "steamcmd" in tools
          and (key := defaults.get(field[5:], {}).get("steam"))):
        choices = testing_branches(manager, projects[key]["target"])
    else:
        raise RolloutError("Choose a storefront from this project.")
    if not choices:
        raise RolloutError("No matching storefront entries found. Enter the address or branch manually.")
    draft = {**_settings_draft("track-testing", values), "action": "track-testing"}
    return {"testing_choices": {**draft, "choices": choices}, "group": group["id"]}


def _rollout_action(state, action: str, values: dict[str, str], principal: str) -> dict:
    from lib import publishing_rollouts as rollouts

    manager = state.publishing
    tools = state.features().tools
    if action == "group-releases":
        from lib.publishing_discovery import configure

        configure(manager, values["group"], values["revision"], values["mode"])
        return {"fragment": "publishing-project-" + values["group"]}
    if action == "group-save":
        group = rollouts.save_group(manager, values["title"], values.get("group", ""))
        return {"fragment": "publishing-project-" + group["id"]}
    if action in {"group-archive", "group-restore"}:
        archive = action == "group-archive"
        rollouts.archive_group(manager, values["group"], values["revision"], archived=archive)
        return {"fragment": "projects" if archive else "publishing-project-" + values["group"]}
    if action == "group-remove":
        if values.get("confirmation") != "yes":
            raise rollouts.RolloutError("Confirm permanent removal of this empty project.")
        rollouts.remove_group(manager, values["group"], values["revision"])
        return {"fragment": "projects"}
    if action == "track-testing":
        from lib.publishing_release_workflow import create_testing_tracks
        from lib.release_management import validate_release_tag

        tag = validate_release_tag(values["tag"]) if values.get("tag") else ""
        scope = values.get("scope", "all") if tag else "all"
        if "lookup" in values:
            return _testing_lookup(manager, values, tools, scope)
        tracks = create_testing_tracks(manager, values["group"], values["revision"], values, tools, scope=scope)
        if tag:
            return {"picker": values["group"], "tag": tag, "scope": scope}
        return {"fragment": "publishing-track-" + tracks[0]["id"]}
    if action == "track-itch":
        from lib.publishing_itch_first import create_itch_tracks
        from lib.release_management import validate_release_tag

        tag = validate_release_tag(values["tag"]) if values.get("tag") else ""
        scope = values.get("scope", "all") if tag else "all"
        tracks = create_itch_tracks(manager, values["group"], values["revision"], set(values.get("itch", "").split()), scope=scope)
        if tag:
            return {"picker": values["group"], "tag": tag, "scope": scope}
        return {"fragment": "publishing-track-" + tracks[0]["id"]}
    if action == "track-save":
        steam = values.get("steam", "")
        branch = values.get("branch", "") if steam else ""
        track = rollouts.save_track(manager, values["group"], values["name"], steam, branch,
                                    values.get("itch", "").split(), track_id=values.get("track", ""),
                                    expected=values.get("revision", ""), edition=values.get("edition", ""),
                                    version_branch=values.get("version_branch", "").strip(),
                                    stable_line=values.get("stable_line", "").strip(),
                                    previous=(values.get("previous_branch")
                                              if branch.strip().lower() in {"default", "public"} else None))
        return {"fragment": "publishing-track-" + track["id"]}
    if action == "track-remove":
        return {"fragment": "publishing-project-" + rollouts.remove_track(manager, values["track"], values["revision"])}
    if action == "rollout-start":
        if "remember" in values and values["remember"] != "yes":
            raise ValueError("Invalid archive mapping preference")
        rollout = rollouts.start_rollout(manager, values["track"], values["revision"], values["version"], tools,
                                         source_revision=values.get("source_revision"),
                                         remember=values.get("remember") == "yes",
                                         archives={key: value for key, value in values.items() if key.startswith("archive.")})
        manager.start_worker(queue="preparation")
        return {"rollout": rollout["id"]}
    rollout_id = values["rollout"]
    if action == "rollout-retry":
        rollouts.retry_rollout_preparation(manager, rollout_id, values["destination"], tools)
        manager.start_worker(queue="preparation")
    elif action == "rollout-itch-check":
        rollouts.check_rollout_channel(manager, rollout_id, values["destination"], tools)
        manager.start_worker(queue="preparation")
    elif action == "rollout-restore":
        rollouts.restore_rollout_archive(manager, rollout_id, values["artifact"])
        manager.start_worker(queue="preparation")
    elif action == "rollout-itch-allow-retry":
        rollouts.allow_rollout_itch_retry(manager, rollout_id, values["run"], values["observed_at"], principal)
    elif action == "rollout-approve":
        rollouts.approve_rollout(manager, rollout_id, values["revision"], principal, tools)
        manager.start_worker()
    elif action == "rollout-previous":
        if (values.get("first") == "yes") == bool(values.get("build_id")):
            raise rollouts.RolloutError("Enter the BuildID the branch keeps, or confirm that Default had no earlier build.")
        rollouts.confirm_previous(manager, rollout_id, values.get("build_id", ""), principal)
    else:
        rollouts.confirm_steam(manager, rollout_id, values["build_id"], principal,
                               version_branch=values.get("version_branch", ""))
    return {"rollout": rollout_id}


def _save_destination(manager, values: dict[str, str]) -> dict:
    from lib.publishing_project_import import github_repository, suggest_destination

    github = github_repository(values["github_repository"]) if values.get("github_repository") else ""
    key = values.get("id", "").strip()
    if not key and values.get("create") == "yes":
        key, existing = suggest_destination(manager, target(values["target"], values["provider"]))
        if existing:
            raise DestinationExists("This target is already configured. Check Projects, including archived destinations.")
    saved = manager.save_project(key, values.get("repository", ""), values["provider"], values["target"],
                                 depot=values.get("depot", ""), username=values.get("username", ""),
                                 record=values.get("record") or ".basaltwater/publishing-complete.json",
                                 hidden=values.get("hidden") == "yes", build_root=values.get("build_root", ""),
                                 archive_root=values.get("archive_root", ""), github_repository=github,
                                 github_workflow=values.get("github_workflow", "").strip() if "github_workflow" in values else None,
                                 github_asset=values.get("github_asset", ""),
                                 github_private=values["github_private"] == "yes" if "github_private" in values else None,
                                 github_prerelease=values.get("github_prerelease") == "yes",
                                 github_storage=values.get("github_storage") if values.get("github_repository") else None,
                                 github_unwrap=values.get("github_unwrap") == "yes",
                                 extra_depots=values.get("extra_depots"), github_attest=values.get("github_attest") == "yes",
                                 github_depot_assets=values.get("github_depot_assets"),
                                 title=values.get("title"), gogs_repository=values.get("gogs_repository"),
                                 create_only=values.get("create") == "yes", expected_settings=values.get("settings_revision", ""))
    show_destination = values.get("create") == "yes" or values.get("settings_revision")
    return {"fragment": ("project-" if show_destination else "destination-settings-") + saved["id"]}


def publishing_action(state, action: str, values: dict[str, str]) -> dict | None:
    dynamic_prefix = {"prepare-depots": "depot_", "rollout-start": "archive."}.get(action)
    fields = {key for key in values if not dynamic_prefix or not key.startswith(dynamic_prefix)}
    if action not in FIELDS or fields - FIELDS[action]:
        raise ValueError("Invalid publishing action")
    manager = state.publishing
    principal = state.manifest["username"]
    if action in publishing_runners.FIELDS:
        if "gh" not in state.features().tools:
            raise publishing_runners.RunnerError("Install GitHub CLI on this publisher first.")
        publishing_runners.operate(manager, action, values, principal)
        return {"runners": values["group"]}
    if action in {"upload", "beta-promote", "rollout-approve"} and values.get("confirmation") != "yes":
        raise ValueError("Approve the exact build and destination before publishing")
    if action in {"destination-archive", "destination-restore", "destination-remove"}:
        from lib.publishing_rollouts import RolloutError, manage_destination

        if action == "destination-remove" and values.get("confirmation") != "yes":
            raise RolloutError("Confirm permanent removal of this destination.")
        manage_destination(manager, values["id"], values["revision"], action)
        return {"fragment": "project-" + values["id"] if action == "destination-restore" else "projects"}
    if action in {"group-save", "group-releases", "group-remove", "group-archive", "group-restore", "track-save", "track-testing", "track-itch", "track-remove",
                  "rollout-start", "rollout-retry", "rollout-approve", "rollout-steam", "rollout-previous", "rollout-itch-check",
                  "rollout-restore", "rollout-itch-allow-retry"}:
        return _rollout_action(state, action, values, principal)
    elif action == "steam-api":
        set_api_key_from_panel(manager, values["key"])
    elif action == "steam-branches":
        refresh_branches(manager, values["run"])
        return {"fragment": "run-" + values["run"]}
    elif action == "steam-beta-check":
        check_unknown_beta(manager, values["release"])
        return {"fragment": "release-" + values["release"]}
    elif action == "beta-prepare":
        release = prepare_beta(manager, values["run"], values["branch"])
        return {"fragment": "release-" + release["id"]}
    elif action == "beta-promote":
        run = queue_beta(manager, values["release"], principal=principal)
        manager.start_worker()
        return {"run": run["id"]}
    elif action == "promote-itch":
        artifact = manager.prepare_itch_promotion(values["artifact"], values["destination"])
        return {"fragment": "build-" + artifact["id"]}
    elif action == "itch-key":
        if "butler" not in state.features().tools:
            raise ValueError("Install Butler before saving an itch.io key")
        state.publishing_auth.save_butler_key(values["api_key"])
    elif action == "login":
        state.publishing_auth.begin(values["provider"], values.get("username", ""))
    elif action == "login-input":
        state.publishing_auth.respond(values["id"], values["challenge"], values["response"])
    elif action == "login-cancel":
        state.publishing_auth.cancel(values["id"])
    elif action == "logout":
        if values["confirmation"] != "remove":
            raise ValueError("Confirm removal")
        state.publishing_auth.logout(values["provider"])
    elif action == "project":
        return _save_destination(manager, values)
    elif action == "prepare":
        from lib.publishing_preparation import queue_preparation

        pin, asset = "", values.get("asset", "")
        if "archive" in values:
            pin, separator, asset = values["archive"].partition("|")
            if not pin or not separator or not asset or "asset" in values:
                raise ValueError("Choose a GitHub release archive")
        request = queue_preparation(manager, values["project"], tag=values.get("tag", ""), asset=asset,
                                    latest=values.get("latest") == "yes", archive_pin=pin,
                                    expected_revision=values.get("revision", ""), remember=values.get("remember", ""),
                                    single_itch_track=values.get("track", ""))
        manager.start_worker(queue="preparation")
        return {"fragment": "preparation-" + request["id"]}
    elif action == "prepare-depots":
        from lib.publishing_preparation import queue_preparation

        request = queue_preparation(manager, values["project"], tag=values["tag"], expected_revision=values["revision"],
                                    depots={key.removeprefix("depot_"): value for key, value in values.items() if key.startswith("depot_")},
                                    remember=values.get("remember", ""))
        manager.start_worker(queue="preparation")
        return {"fragment": "preparation-" + request["id"]}
    elif action == "prepare-retry":
        from lib.publishing_preparation import retry_preparation

        request = retry_preparation(manager, values["preparation"])
        manager.start_worker(queue="preparation")
        return {"fragment": "preparation-" + request["id"]}
    elif action == "itch-preview":
        if "butler" not in state.features().tools:
            raise ValueError("Install Butler before comparing builds")
        queue_preview(manager, values["artifact"])
        manager.start_worker(queue="preparation")
    elif action == "steam-preview":
        if "steamcmd" not in state.features().tools:
            raise ValueError("Install SteamCMD before previewing a build")
        queue_steam_preview(manager, values["artifact"])
        manager.start_worker(queue="preparation")
    elif action == "upload":
        run = manager.upload(values["artifact"], principal=principal)
        if run["state"] == "queued":
            manager.start_worker()
        return {"run": run["id"]}
    elif action == "artifact-review":
        manager.authorize_artifact_text(values["artifact"], values["path"], values["draft"])
        return {"fragment": "build-" + values["artifact"]}
    elif action == "artifact-draft":
        draft = manager.prepare_bundled_text(values["artifact"], values["path"])
        return {"fragment": "draft-" + draft["id"]}
    elif action == "artifact-restore":
        from lib.publishing_preparation import queue_archive_restore

        request = queue_archive_restore(manager, values["artifact"])
        manager.start_worker(queue="preparation")
        return {"fragment": "preparation-" + request["id"]}
    elif action == "artifact-remove":
        from lib.publishing_storage_plan import StoragePlanError

        if not values.get("artifact"):
            raise StoragePlanError("Select at least one build to preview cleanup.")
        return {"storage_selection": values["artifact"].split()}
    elif action == "storage-remove":
        from lib.publishing_storage_plan import remove_selected, StoragePlanError

        if values.get("confirmation") != "yes":
            raise StoragePlanError("Preview the cleanup and confirm the exact selection.")
        remove_selected(manager, values["selected"].split(), values["revision"])
        return {"fragment": "storage"}
    elif action == "cancel":
        manager.cancel(values["run"])
        return {"run": values["run"]}
    elif action == "reconcile":
        manager.reconcile_from_panel(values["run"], values["outcome"], values["receipt"], principal)
        return {"run": values["run"]}
    elif action == "itch-browser-play":
        from lib.publishing_browser_play import confirm_browser_play
        from lib.publishing_rollouts import RolloutError

        if values.get("confirmation") != "yes":
            raise RolloutError("Play the game on itch.io and check the confirmation box first.")
        return confirm_browser_play(manager, identifier(values["run"]), principal,
                                    rollout=identifier(values["rollout"]) if "rollout" in values else "")
    elif action == "itch-status":
        if "butler" not in state.features().tools:
            raise ValueError("Install Butler before checking itch.io status")
        queue_check(manager, values["run"])
        manager.start_worker(queue="preparation")
        return {"run": values["run"]}
    elif action == "itch-allow-retry":
        allow_retry_from_panel(manager, values["run"], values["observed_at"], principal)
        return {"run": values["run"]}
    elif action == "release":
        release = manager.create_release(values["run"], values["branch"])
        return {"fragment": "release-" + release["id"]}
    elif action == "release-confirm":
        manager.confirm_release_from_panel(values["release"], values["build_id"], principal)
        return {"fragment": "release-" + values["release"]}
    elif action == "schedule":
        job = manager.schedule(values["project"], int(values["interval"]), source=values.get("source", ""))
        return {"fragment": "job-" + job["id"]}
    elif action == "job":
        manager.job_action(values["job"], values["action"])
        return {"fragment": "jobs" if values["action"] == "remove" else "job-" + values["job"]}
    elif action == "job-edit":
        manager.edit_schedule(values["job"], int(values["interval"]))
        return {"fragment": "job-" + values["job"]}
    elif action == "writing-task":
        return manager.writing_task(values["project"], values["language"], values["instructions"], source=values.get("source", ""))
    elif action == "draft":
        draft = manager.draft(values["project"], values["language"], values["title"], values["body"], source=values.get("source", ""),
                      replaces=values.get("replaces", ""), release=values.get("release", ""), publish_at=utc_instant(values.get("publish_at", "")), late_minutes=int(values["late_minutes"]))
        return {"fragment": "draft-" + draft["id"]}
    elif action == "review":
        if values["decision"] not in {"approve", "changes"}:
            raise ValueError("Choose a review decision")
        manager.review_from_panel(values["draft"], values["hash"], principal, approve=values["decision"] == "approve")
        return {"fragment": "draft-" + values["draft"]}
    elif action == "export":
        return manager.export(values["draft"])
    elif action == "handoff":
        manager.export(values["draft"], dispatch=True)
        return {"fragment": "draft-" + values["draft"]}
    elif action == "post-confirm":
        if values["confirmation"] != "reviewed":
            raise ValueError("Confirm final provider text review")
        manager.confirm_post_from_panel(values["draft"], values["url"], principal)
        return {"fragment": "draft-" + values["draft"]}
    return None
