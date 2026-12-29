"""CLI for shared desktop lifecycle and bounded native application control."""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import time
from typing import TYPE_CHECKING

from desktop.receipts import DesktopRequestError, confirm_input_completion
from lib.cli_parser import LazySubParsersAction
from lib.lazy_imports import lazy_names
from lib.tool_results import add_json_to_leaves, artifact, exception_issue, from_report, report_artifacts, write_result
from lib.validation import validate_filesystem_path

if TYPE_CHECKING:
    from desktop import client
    from desktop import session_runtime as runtime

_INPUT_KINDS = ("key", "keycode", "text", "click", "move", "drag", "relative", "scroll", "touch")
_WINDOW_OPERATIONS = ("focus", "move", "resize", "maximize", "minimize", "restore", "close")
__getattr__, _lazy = lazy_names(globals(), {
    "client": ("desktop.client", None),
    "runtime": ("desktop.session_runtime", None),
})


class _NativeBackendAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, True)
        screenshot = getattr(parser, "native_screenshot_parser", None)
        if screenshot is not None:
            screenshot.description = "KDE Wayland: capture the consent-selected monitor. Window capture is unavailable."
            for action in screenshot._actions:
                if action.dest in ("window", "active_window", "require_active"):
                    action.help = argparse.SUPPRESS


class _RecipeUsageError(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(self.const)


def _add_lazy_command(commands: argparse._SubParsersAction, name: str, help_text: str, module_name: str,
                      builder_name: str, *, add_json: bool = True) -> None:
    def _loader(proxy) -> None:
        import importlib

        getattr(importlib.import_module(module_name), builder_name)(proxy)
        if add_json:
            add_json_to_leaves(commands.choices[name], default=True)

    commands.add_parser(name, help=help_text, _loader=_loader)


def add_desktop_subparser(subparsers: argparse._SubParsersAction, *, direct_command: str | None = None) -> None:
    """Keep direct controller calls independent of development and session setup."""
    parser = subparsers.add_parser("desktop", help="Use the shared Debian desktop or opt in to native CachyOS automation")
    parser.add_argument("--native", action=_NativeBackendAction, nargs=0, default=False,
                        help="Use KDE Wayland portal automation on CachyOS; start requests user consent")
    commands = parser.add_subparsers(dest="desktop_command", required=True, action=LazySubParsersAction)
    if direct_command is None:
        _add_workflow_commands(commands)
    if direct_command in (None, "evidence"):
        def _load_evidence_and_audio(proxy) -> None:
            from desktop.qa_cli import add_qa_parser

            evidence = proxy.add_parser(
                "evidence",
                help="Record manual launches, inputs and captures with project/task provenance",
            )
            evidence_commands = evidence.add_subparsers(dest="evidence_command", required=True)
            add_qa_parser(proxy, evidence_commands)
            if direct_command is None:
                _add_evidence_session_commands(evidence_commands)
            add_json_to_leaves(evidence, default=True)
            if "audio" in commands.choices:
                add_json_to_leaves(commands.choices["audio"], default=True)

        commands.add_parser(
            "evidence",
            help="Record manual launches, inputs and captures with project/task provenance",
            _loader=_load_evidence_and_audio,
        )
        if direct_command is None:
            commands.add_parser(
                "audio",
                help="Application-only PipeWire capture and offline WAV analysis",
                _loader=_load_evidence_and_audio,
            )
            _add_session_commands(commands)
    elif direct_command == "status":
        commands.add_parser("status")
    elif direct_command == "windows":
        windows = commands.add_parser("windows")
        windows.add_argument("--save-output", action="store_true", help="Save full JSON privately and print a bounded preview")
    elif direct_command == "gamepad":
        _add_lazy_command(commands, "gamepad", "Bounded Linux virtual controller for the selected desktop",
                          "desktop.gamepad_qa", "add_gamepad_parser", add_json=True)
    if direct_command in (None, "screenshot", "map-point"):
        _add_capture_commands(parser, commands)
    if direct_command in (None, "window", "wait", "sequence", "inspect", "element", "wait-element"):
        _add_application_commands(commands)
    if direct_command in (None, "input"):
        _add_input_command(commands)
    for name in list(commands.choices):
        if name not in commands._name_parser_map._loaders and name != "develop":
            add_json_to_leaves(commands.choices[name], default=name != "check-blocking")


def _add_workflow_commands(commands: argparse._SubParsersAction) -> None:
    preflight = commands.add_parser("preflight", help="Read-only compact manifest/provenance/status bundle with explicit gaps")
    preflight.add_argument("--repository", default=".")
    preflight.add_argument("--managed-source")
    preflight.add_argument("--expect-revision", help="Compare source to a full Basaltwater commit ID")
    preflight.add_argument("--instruction", action="append", default=[], help="Relevant required file; repeat up to 16, return retrievable range checklist")
    preflight.add_argument("--output", help="New private evidence directory outside Git")
    instructions = commands.add_parser("instructions", help="Read at most 4000 Unicode characters with explicit remaining ranges")
    instructions.add_argument("path")
    instructions.add_argument("--start", type=int, default=0)
    instructions.add_argument("--characters", type=int, default=4000)
    instructions.add_argument("--sha256", help="Refuse a changed file when continuing a bounded read")
    _add_lazy_command(commands, "develop", "Check projects and supervise native development tasks without screen control",
                      "desktop.development", "add_development_parser", add_json=False)
    _add_lazy_command(commands, "gamepad", "Bounded Linux virtual controller for the selected desktop",
                      "desktop.gamepad_qa", "add_gamepad_parser", add_json=True)
    _add_lazy_command(commands, "team", "Prepare worker briefs, share observations, and assign local desktop ownership",
                      "desktop.team_cli", "add_team_parser", add_json=True)


def _add_evidence_session_commands(evidence_commands: argparse._SubParsersAction) -> None:
    recording = evidence_commands.add_parser("start")
    recording_project = recording.add_mutually_exclusive_group(required=True)
    recording_project.add_argument("--project", help="Existing project or worktree directory")
    recording_project.add_argument("--project-from-recording", metavar="ARTIFACT",
                                   help="Reuse the project directory from a finished recording JSON")
    finishing = evidence_commands.add_parser("finish", help="Stop and finalize recording; does not close the application",
        description="Stop and finalize recording. This does not close applications or prove their exit. "
                    "When recording cleanup, quit the owned application normally and verify its window and launch status first. "
                    "Leave the shared desktop session running.")
    finalizing = evidence_commands.add_parser("finalize", help="Finalize a saved recording after helper exit or interrupted collection")
    finalizing.add_argument("artifact")
    verifying = evidence_commands.add_parser("verify", help="Check recorded capture files without contacting the desktop or modifying evidence")
    verifying.add_argument("artifact")
    verifying.add_argument("--retention", nargs=2, action="append", default=[], metavar=("RECEIPT", "SHA256"),
                           help="Explicitly pinned wait receipt for intentional ring evictions; repeat up to 16")
    for command in (finishing, finalizing):
        command.add_argument("--task", action="append", default=[], help="Also attach a pre-existing development task; repeat as needed")
        command.add_argument("--renderer", help="Renderer/device observed in the application's log; recorded as operator-observed")


def _add_session_commands(commands: argparse._SubParsersAction) -> None:
    _add_lazy_command(commands, "accessibility-record",
                      "Native: record a bounded AT-SPI timeline for one PID",
                      "desktop.accessibility_recording", "add_recording_parser", add_json=True)
    for name in ("status", "stop", "logout", "windows", "doctor", "handoff", "revoke"):
        help_args = ({"help": "Open the human control window; changes no permission. KDE: desktop --native handoff",
                      "description": "Open the human control window without transferring ownership or changing agent permission. "
                                     "On CachyOS use: basaltw desktop --native handoff"} if name == "handoff" else {})
        command = commands.add_parser(name, **help_args)
        if name == "handoff":
            command.add_argument("--native", action=_RecipeUsageError, nargs=0, dest="misplaced_native",
                                 default=argparse.SUPPRESS, help=argparse.SUPPRESS,
                                 const="Place --native before handoff: basaltw desktop --native handoff")
        if name == "windows":
            command.add_argument("--save-output", action="store_true", help="Save full JSON privately and print a bounded preview")
    wake = commands.add_parser("wake", help="Native KDE: wake sleeping displays without keyboard/pointer input; requires enabled agent control")
    starting = commands.add_parser("start")
    starting.add_argument("--remember", action="store_true", help="Native opt-in to a reusable KDE grant; initial approval remains required")
    starting.add_argument("--touch", action="store_true", help="Native: explicitly request touchscreen consent for bounded multitouch gestures")
    starting.add_argument("--session-seconds", type=int, default=0, help="Optional native lifetime, 60–28800 seconds; 0 (default) is unlimited")
    renewal = commands.add_parser("renew", help="Change an optional native backend lifetime without changing agent permission")
    renewal.add_argument("--generation", required=True)
    renewal.add_argument("--seconds", type=int, default=0)
    commands.add_parser("smoke", help="Verify native editing, saving and dialog control in a disposable GTK window")
    blocking = commands.add_parser("check-blocking", help="Test the selected browser on a local filter fixture")
    blocking.add_argument("--browser", choices=("firefox", "chromium", "librewolf"), required=True)
    blocking.add_argument("--flatpak", action="store_true", help="Launch the system Flathub browser")
    blocking.add_argument("--timeout", type=int, default=90, metavar="SECONDS")
    blocking.add_argument("--json", action="store_true")


def _add_capture_commands(parser: argparse.ArgumentParser, commands: argparse._SubParsersAction) -> None:
    screenshot = commands.add_parser("screenshot", description="Debian: capture the desktop or a selected window. With --native: selected monitor only.")
    parser.native_screenshot_parser = screenshot
    screenshot.add_argument("--output", help="New PNG path; defaults to private Pictures/basaltwater artifact storage")
    screenshot.add_argument("--compact", action="store_true", help="Return capture metadata without the status envelope; use status/doctor for diagnostics")
    screenshot.add_argument("--preview-width", type=int, help="Also retain a private preview up to this width (1–2048)")
    screenshot.add_argument("--max-age-seconds", type=int, default=60,
                            help="Observation lifetime, 1–600 seconds (default: 60); longer ages suit stable, untimed scenes")
    screenshot.add_argument("--next-frame", action="store_true", help="Native: skip the initial PipeWire sample and await a subsequent sample (8-second frame budget)")
    screenshot.add_argument("--crop", nargs=4, type=int, metavar=("X", "Y", "WIDTH", "HEIGHT"), help="Native: crop selected-monitor pixels and return image_origin for coordinate mapping")
    screenshot.add_argument("--require-active", action="store_true",
                            help="Debian: refuse capture if the selected --window is not the active window")
    # Keep the window group last. When --native hides the whole group, early
    # Python 3.11 argparse fails to wrap usage if another option follows it.
    add_json_to_leaves(screenshot, default=True)
    target = screenshot.add_mutually_exclusive_group()
    target.add_argument("--window", help="Capture a window ID from 'desktop windows'")
    target.add_argument("--active-window", action="store_true", help="Capture the active application without changing focus")
    mapping = commands.add_parser("map-point", help="Convert source-PNG or presented-view points to desktop/monitor pixels without input")
    mapping.add_argument("--geometry", nargs=2, type=int, metavar=("WIDTH", "HEIGHT"),
                         help="Full-monitor geometry from the screenshot metadata")
    point_space = mapping.add_mutually_exclusive_group(required=True)
    point_space.add_argument("--view-geometry", nargs=2, type=int, metavar=("WIDTH", "HEIGHT"),
                             help="Dimensions of the entire PNG as presented, excluding viewer margins")
    point_space.add_argument("--image-coordinates", action="store_true",
                             help="Points are pixels in the source PNG, e.g. a verified crop center; no viewer transform is claimed")
    point_space.add_argument("--preview-coordinates", action="store_true",
                             help="Use exact preview PNG pixels from the saved capture receipt")
    mapping.add_argument("--crop", nargs=4, type=int, metavar=("X", "Y", "WIDTH", "HEIGHT"),
                         help="Same monitor-pixel crop used for the screenshot; omit for a full capture")
    mapping.add_argument("--x", required=True, type=int, help="Local x in the selected source-image or presented-view space")
    mapping.add_argument("--y", required=True, type=int, help="Local y in the selected source-image or presented-view space")
    mapping.add_argument("--to-x", type=int, help="Optional drag endpoint x in the same coordinate space")
    mapping.add_argument("--to-y", type=int, help="Optional drag endpoint y in the same coordinate space")
    mapping.add_argument("--capture", metavar="CAPTURE_RECEIPT.json",
                         help="JSON capture receipt (maximum 64 KiB); checks the fresh frame against status without capturing")
    mapping.add_argument("--view-origin", nargs=2, type=int, metavar=("LEFT", "TOP"),
                         help="Presented image content origin inside a viewer; points include these margins (requires --capture)")


def _add_application_commands(commands: argparse._SubParsersAction) -> None:
    execute = commands.add_parser("exec")
    execute.add_argument("--wait-window", help="Wait for a visible window with this literal title substring")
    execute.add_argument("--timeout", type=float, default=15)
    execute.add_argument("argv", nargs=argparse.REMAINDER)
    opening = commands.add_parser("open", help="Open a local document with its default application")
    opening.add_argument("path")
    opening.add_argument("--reveal", action="store_true", help="Open its parent directory")
    opening.add_argument("--wait-window")
    opening.add_argument("--timeout", type=float, default=15)
    window = commands.add_parser("window", help="Request a normal window-manager action",
        description="Request a window-manager action, then verify its result. Close can be blocked by an application dialog. "
                    "Use wait --condition absent and check the owned launch status; a close request alone does not prove exit.")
    window.add_argument("operation", choices=_WINDOW_OPERATIONS)
    window.add_argument("--window", required=True)
    window.add_argument("--identity", required=True, help="Window identity from 'desktop windows'")
    window.add_argument("--generation", required=True)
    for name in ("x", "y", "width", "height"):
        window.add_argument(f"--{name}", type=int)
    waiting = commands.add_parser("wait", help="Wait for an observed window condition without holding control")
    waiting.add_argument("--window")
    waiting.add_argument("--title")
    waiting.add_argument("--pid", type=int)
    waiting.add_argument("--condition", choices=("present", "visible", "absent", "active"), default="visible")
    waiting.add_argument("--timeout", type=float, default=15)
    waiting.add_argument("--generation")
    waiting.add_argument("--save-output", action="store_true", help="Save full JSON privately and print a bounded preview")
    for waiter in (execute, opening, waiting):
        waiter.add_argument("--exclude-title", dest="exclude_titles", action="append", metavar="TEXT",
                            help="Ignore titles containing this literal substring; repeat up to 16 times")
        waiter.add_argument("--stable-seconds", type=float, default=0, metavar="SECONDS",
                            help="Require the same matching windows for 0–5 seconds (default: 0)")
    launch = commands.add_parser("launch-status")
    launch.add_argument("launch")
    launch.add_argument("--generation", required=True)
    sequence = commands.add_parser("sequence", help="Run up to 20 JSON actions within 20 seconds; screenshot after_ms delays total at most 5000 ms")
    sequence.add_argument("path", metavar="PLAN.json", help="UTF-8 JSON array of action objects (maximum 64 KiB)")
    sequence.add_argument("--generation", required=True)
    sequence.add_argument("--save-output", action="store_true", help="Retain all completion/failure/timing receipts privately and return their artifact path")
    control = commands.add_parser("control", help="Change Debian XRDP agent permission. KDE: desktop --native handoff")
    control.add_argument("operation", choices=("enabled", "human-override", "disabled"))
    control.add_argument("--human-approved", action="store_true", help="Confirm explicit human approval for this state change; a desktop task alone is insufficient")
    duration = control.add_mutually_exclusive_group()
    duration.add_argument("--seconds", type=int, default=900, help="Human override duration, 60–86400 seconds (default: 900)")
    duration.add_argument("--indefinite", action="store_true", help="Keep human override until explicitly changed")
    inspect = commands.add_parser("inspect", help="Read a bounded AT-SPI tree for one application")
    inspect.add_argument("--pid", required=True, type=int)
    inspect.add_argument("--name", help="Exact accessible name")
    inspect.add_argument("--role", help="Exact accessible role")
    inspect.add_argument("--root", help="Inspect only this observed element and its descendants")
    inspect.add_argument("--generation", help="Required with --root; use the observed session generation")
    inspect.add_argument("--save-output", action="store_true", help="Save full JSON privately and print a bounded preview")
    element = commands.add_parser("element", help="Act on a recent accessibility reference")
    element.add_argument("operation", choices=("invoke", "set-text", "focus"))
    element.add_argument("--ref", required=True)
    element.add_argument("--generation", required=True)
    element.add_argument("--action-name")
    element.add_argument("--text")
    semantic_wait = commands.add_parser("wait-element", help="Wait for a uniquely matched accessible control")
    semantic_wait.add_argument("--pid", required=True, type=int)
    semantic_wait.add_argument("--name")
    semantic_wait.add_argument("--role")
    semantic_wait.add_argument("--root", help="Wait within this observed subtree")
    semantic_wait.add_argument("--state", choices=("present", "absent", "enabled", "showing", "focused"), default="present")
    semantic_wait.add_argument("--text", help="Exact complete text to wait for")
    semantic_wait.add_argument("--timeout", type=float, default=15)
    semantic_wait.add_argument("--generation", required=True)
    semantic_wait.add_argument("--save-output", action="store_true", help="Save full JSON privately and print a bounded preview")


def _add_input_command(commands: argparse._SubParsersAction) -> None:
    action = commands.add_parser("input", help="Apply bounded input; bind keyboard input directly to a capture receipt")
    action.add_argument("--generation", help="Required with --geometry unless using --capture")
    action.add_argument("--observation", help="Bind input to the latest screenshot's single-use observation_id")
    action.add_argument("--geometry", nargs=2, type=int, metavar=("WIDTH", "HEIGHT"),
                        help="Full desktop or monitor dimensions; required with --generation unless using --capture")
    action.add_argument("--capture", metavar="CAPTURE_RECEIPT.json",
                        help="For key, keycode or text, use this saved JSON receipt (maximum 64 KiB) instead of explicit context flags")
    action.add_argument("kind", choices=_INPUT_KINDS)
    action.add_argument("--key")
    action.add_argument("--codes", nargs="+", type=int, help="Physical chord: 1–8 distinct Linux evdev keyboard codes (1–255), e.g. 29 30 for Ctrl+A; no XKB +8 offset")
    action.add_argument("--text")
    action.add_argument("--delay-ms", type=int, help="Pace text characters by 1–100 ms (20-second budget); useful for Blender's console")
    action.add_argument("--hold-ms", type=int, help="Native key/button press duration, 0–5000 ms; e.g. 120 for game buttons")
    action.add_argument("--x", type=int)
    action.add_argument("--y", type=int)
    action.add_argument("--dx", type=int, help="Native relative logical units (-4096..4096) or discrete scroll steps (-100..100)")
    action.add_argument("--dy", type=int, help="Native relative logical units or scroll steps; negative scroll is up/left")
    action.add_argument("--frames", metavar="FILE", help="Native touch: path to a JSON file containing 2–128 complete contact frames within 5000 ms, final contacts empty")
    action.add_argument("--to-x", type=int, help="Native drag endpoint in full-monitor capture pixels")
    action.add_argument("--to-y", type=int)
    action.add_argument("--duration-ms", type=int, help="Native drag duration, 1–5000 ms (default: 300)")
    action.add_argument("--button", type=int, choices=range(1, 10), default=1,
                        help="1 left, 2 middle, 3 right, 4/5 vertical wheel, 6/7 horizontal wheel; native 8 side/9 extra; drag uses 1–3")
    observation = action.add_argument_group("Post-input observation (choose one mode)")
    observation.add_argument("--observe", action="store_true", help="After completed input, settle and capture again; native skips the initial sample; never replay on capture failure")
    observation.add_argument("--observe-task", metavar="TASK", help="After completed input, wait for this running development task to exit without capturing")
    observation.add_argument("--observe-process", action="append", metavar="PROCESS_JSON",
                             help="After completed input, wait for the identity in an evidence process.json to disappear without capturing; repeat for up to 16 PIDs")
    action.add_argument("--task-timeout", type=int, help="Task observation deadline in seconds (1–60, default: 10)")
    action.add_argument("--process-timeout", type=int, help="Shared process observation deadline in seconds (1–60, default: 10)")
    action.add_argument("--observe-window", help="Debian: capture only this window ID after input (requires --observe); never falls back to the desktop")
    action.add_argument("--settle-ms", type=int, help="Settling delay for --observe, 0–5000 ms (default: 120)")
    action.add_argument("--output", help="New PNG path for --observe; defaults to private artifact storage")
    action.add_argument("--preview-width", type=int, help="Retain a preview with --observe (1–2048 pixels)")


_MUTATIONS = {"accessibility-record", "audio", "control", "element", "evidence", "exec", "gamepad",
              "handoff", "input", "logout", "open", "renew", "revoke", "screenshot", "sequence", "smoke", "start", "stop", "wake", "window"}


def _desktop_result(command: str, result: dict, *, issue: str = "desktop_operation_failed") -> dict:
    observation = result.get("observation")
    if not isinstance(observation, dict):
        observation = {}
    preview_error = result.get("preview_error") or observation.get("preview_error")
    error = result.get("error") or preview_error
    ok = not (error or result.get("ok") is False or result.get("healthy") is False or
              result.get("state") == "failed" or result.get("state") == "stopped" and result.get("last_failure"))
    if ok:
        return from_report(result, ok=True, issue=issue, error="")
    if command in _MUTATIONS:
        receipt = result.get("failed_action") or result
        delivery = receipt.get("input_delivery")
        effect = receipt.get("effect") or {"not-sent": "none", "completed": "applied", "partial": "partial"}.get(delivery, "unknown")
        stage = receipt.get("stage") or receipt.get("dispatch_stage", command).replace("-", "_")
        if command == "sequence" and result.get("completed") and effect != "unknown":
            effect = "partial"
        if result.get("launch"):
            effect = "applied"
        if preview_error and not result.get("error") and result.get("ok") is not False:
            stage, effect = "capture_preview", "applied"
        result = {**result, "stage": result.get("stage") or stage, "effect": result.get("effect") or effect}
    return from_report(result, ok=False, issue=issue, error=error or f"Desktop {command} failed. Inspect the returned details.")


def _capture_artifacts(command: str, result: dict) -> dict:
    from desktop.observations import capture_image_artifacts, retain_capture_receipt

    observations = []
    failed_capture = None
    if command == "screenshot":
        observations.append(result)
    elif command == "input":
        if isinstance(result.get("observation"), dict):
            observations.append(result["observation"])
        failed_capture = result.get("observation_failure")
    elif command == "sequence":
        observations.extend(item for item in result.get("results", []) if item.get("observation_id") and item.get("output"))
        failed_capture = result.get("failed_action")
    if isinstance(failed_capture, dict) and failed_capture.get("output"):
        observations.append({**failed_capture, "ok": False})
    started = time.monotonic_ns()
    files = []
    for observation in observations:
        images = capture_image_artifacts(observation)
        files.extend(images)
        if (not images or observation.get("error") or observation.get("ok") is False
                or not observation.get("observation_id")):
            continue
        try:
            files.append(retain_capture_receipt(observation))
        except (OSError, RuntimeError, ValueError) as exc:
            primary_failure = (result.get("error") or result.get("preview_error") or
                               observation.get("preview_error") or result.get("ok") is False)
            result = {**result, "receipt_save_error": str(exc)}
            if not primary_failure:
                result.update(error=str(exc), issue="artifact_save_failed", stage="retain_capture", effect="applied")
    if files and command != "sequence":
        finished = time.monotonic_ns()
        result = {**result, "timing": {**result.get("timing", {}),
                  "capture_artifacts_ms": (finished - started) / 1e6, "capture_result_ready_monotonic_ns": finished}}
    return {**result, "artifacts": files} if files else result


_EVIDENCE_KINDS = {
    "run": "run_ledger", "start": "recording", "finish": "recording", "status": "recording",
    "verify": "recording", "finalize": "recording", "records": "record_bundle", "timeline": "timeline",
    "closeout": "closeout_receipt", "process": "process_snapshot", "conditional": "conditional_report",
    "corpus": "corpus_summary", "perception": "perception_report",
}


def _evidence_artifacts(args: argparse.Namespace, result: dict) -> dict:
    command = args.desktop_command
    if command == "evidence":
        kind = _EVIDENCE_KINDS.get(args.evidence_command, "media_manifest")
    elif command == "audio":
        kind = "audio_analysis" if args.audio_command == "analyze" else "audio_capture"
    else:
        kind = {"preflight": "preflight_report", "accessibility-record": "accessibility_recording",
                "gamepad": "input_receipt", "team": "team_record"}.get(command)
    if kind is None:
        return result
    files = report_artifacts(result, {"artifact": (kind, "application/json"),
                                      "report": ("review_notes", "text/markdown"),
                                      "preview": ("point_preview", "image/png")})
    if command == "team" and args.team_command == "view":
        files.extend({**artifact("team_view", entry["artifact"], "image/png"), "sha256": entry["sha256"]}
                     for entry in result["views"])
    return {**result, "artifacts": files} if files else result


def _validate_input_observation_options(args: argparse.Namespace) -> None:
    if args.capture is not None:
        if args.kind not in ("key", "keycode", "text"):
            raise ValueError("--capture on input is for key, keycode or text; use map-point for pointer targets")
        if any(value is not None for value in (args.generation, args.geometry, args.observation)):
            raise ValueError("--capture supplies --generation, --geometry and --observation. Choose the capture receipt or explicit flags.")
    elif args.generation is None or args.geometry is None:
        raise ValueError("Input requires --generation and full --geometry from the inspected capture. For keyboard input, use --capture CAPTURE_RECEIPT.json.")
    if sum((args.observe, args.observe_task is not None, args.observe_process is not None)) > 1:
        raise ValueError("Choose only one of --observe, --observe-task or --observe-process")
    if args.settle_ms is not None and not 0 <= args.settle_ms <= 5000:
        raise ValueError("Observation settling delay must be 0–5000 ms")
    if not args.observe and (args.output is not None or args.settle_ms is not None
                             or args.observe_window is not None or args.preview_width is not None):
        raise ValueError("Observation output, preview, window and settling delay require --observe")
    if args.task_timeout is not None and args.observe_task is None:
        raise ValueError("--task-timeout requires --observe-task")
    if args.process_timeout is not None and args.observe_process is None:
        raise ValueError("--process-timeout requires --observe-process")


def _read_capture_context(path: str) -> dict:
    from lib.atomic_io import read_json_file

    validate_filesystem_path(path, must_exist=True)
    message = "Use the saved JSON receipt (frame.json), not the PNG or a directory"
    if Path(path).is_dir() or Path(path).suffix.lower() == ".png":
        raise ValueError(message)
    try:
        capture = read_json_file(path, max_bytes=65536)
    except FileNotFoundError as exc:
        raise ValueError(f"Capture receipt disappeared before it could be read: {path}") from exc
    except ValueError as exc:
        raise ValueError(message) from exc
    if not isinstance(capture, dict):
        raise ValueError("Expected a screenshot JSON receipt")
    return capture


def run_desktop_command(args: argparse.Namespace) -> int:
    if args.desktop_command == "check-blocking":
        from desktop.blocking_check import run_check
        try:
            result = run_check(args.browser, flatpak=args.flatpak, timeout=args.timeout)
        except (OSError, ValueError, RuntimeError) as exc:
            result = {"ok": False, "issue": exception_issue(exc), "error": str(exc)}
        if args.json:
            return write_result(from_report(result, ok=result["ok"], issue="check_failed", error="Browser filtering check failed."))
        elif result["ok"]:
            print(f"{args.browser} loaded the control and blocked the ad script.")
        else:
            print(f"{args.browser} filtering check failed ({result.get('error') or result['issue']}).")
        return 0 if result["ok"] else 1
    if args.desktop_command == "develop":
        from desktop.development import run_development_command
        return run_development_command(args)
    runtime_mod = _lazy("runtime")
    backend = runtime_mod
    if getattr(args, "native", False):
        from desktop import native_session
        backend = native_session
    try:
        command = args.desktop_command
        input_capture = None
        if command == "input":
            _validate_input_observation_options(args)
            if args.capture is not None:
                input_capture = _read_capture_context(args.capture)
        control_command = "basaltw desktop --native" if backend is not runtime_mod else "basaltw desktop"
        if command == "gamepad":
            from desktop.gamepad_qa import run_command
            result = run_command(args, native=backend is not runtime_mod)
        elif command == "team":
            from desktop.team_cli import run_team_command
            result = run_team_command(args, backend=backend, native=backend is not runtime_mod)
        elif command == "preflight":
            from desktop.preflight import preflight
            result = preflight(args.repository, backend=backend, native=backend is not runtime_mod,
                               managed_source=args.managed_source, expected_revision=args.expect_revision,
                               instructions=args.instruction, output=args.output)
        elif command == "instructions":
            from desktop.preflight import instruction_page
            result = instruction_page(args.path, start=args.start, characters=args.characters, sha256=args.sha256)
        elif command == "evidence" and args.evidence_command in (
                "workspace", "report", "run", "process", "closeout", "window", "timing", "records", "corpus",
                "perception", "conditional"):
            from desktop.qa_cli import run_qa_command
            result = run_qa_command(args, backend=backend)
        elif command == "accessibility-record":
            from desktop.accessibility_recording import run_recording_command
            result = run_recording_command(args)
        elif command == "audio" or (command == "evidence" and args.evidence_command in ("crop", "verify-crop", "point-preview", "excerpt", "export", "timeline")):
            if backend is runtime_mod and command == "audio" and args.audio_command != "analyze":
                raise ValueError("Native QA tools require --native")
            from desktop.qa_cli import run_qa_command
            result = run_qa_command(args)
        elif command == "map-point":
            from desktop.coordinates import map_capture_points, map_observation_points
            if args.capture is not None:
                if args.geometry is not None or args.crop is not None:
                    raise ValueError("--capture supplies geometry/crop; omit --geometry and --crop. Pass the saved JSON receipt, not its PNG")
                capture = _read_capture_context(args.capture)
                view_geometry = args.view_geometry
                if args.preview_coordinates:
                    if args.view_origin is not None:
                        raise ValueError("Preview coordinates use PNG pixels without viewer margins")
                    observation = capture.get("observation", capture)
                    preview = observation.get("preview") if isinstance(observation, dict) else None
                    if not isinstance(preview, dict) or not isinstance(preview.get("geometry"), list):
                        raise ValueError("Capture receipt has no preview geometry")
                    view_geometry = preview["geometry"]
                result = map_observation_points(capture, backend.status(), view_geometry, args.x, args.y,
                    view_origin=args.view_origin, to_x=args.to_x, to_y=args.to_y,
                    image_coordinates=args.image_coordinates)
                if args.preview_coordinates:
                    result["point_space"] = "preview-image"
            else:
                if args.preview_coordinates:
                    raise ValueError("--preview-coordinates requires --capture")
                if args.view_origin is not None:
                    raise ValueError("--view-origin requires --capture")
                result = map_capture_points(args.geometry, args.view_geometry, args.x, args.y,
                                            crop=args.crop, to_x=args.to_x, to_y=args.to_y,
                                            image_coordinates=args.image_coordinates)
        elif command == "evidence":
            from desktop.evidence import finalize, project_from_recording, recording_project, verify
            operation = args.evidence_command
            if operation == "verify":
                result = verify(args.artifact, retention=args.retention)
            elif operation == "finalize":
                result = finalize(args.artifact, tasks=args.task, renderer=args.renderer)
            else:
                project = None
                if operation == "start":
                    if args.project_from_recording is not None:
                        project = project_from_recording(args.project_from_recording)
                    else:
                        validate_filesystem_path(args.project)
                        project = recording_project(str(Path(args.project).expanduser().resolve()))
                current = backend.status()
                payload = {"action": "evidence", "operation": operation, "generation": current.get("generation")}
                if project is not None:
                    payload["project"] = project
                result = backend.request(payload)
                if project is not None:
                    result = {**result, "project": project}
                if operation == "finish":
                    recording_path = result["artifact"]
                    try:
                        result = finalize(recording_path, tasks=args.task, renderer=args.renderer)
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                        result = {**result, "error": f"Recording saved; finalization failed: {exc}", "stage": "finalization", "effect": "partial"}
        elif command == "status":
            result = backend.status()
        elif command == "wake":
            if backend is runtime_mod:
                raise ValueError("Display wake requires --native in the existing KDE Wayland session")
            result = backend.wake()
        elif command == "handoff" and backend is not runtime_mod:
            backend.check_session()
            process = subprocess.Popen(
                ["/usr/bin/python3", str(Path(backend.__file__).with_name("native_handoff.py"))],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            result = {"pid": process.pid, "control_window_requested": True, "window_visibility": "unverified",
                      "ownership_transferred": False, "permission_changed": False, "desktop_preserved": True}
        elif command == "start":
            if backend is runtime_mod:
                if args.remember or args.touch or args.session_seconds != 0:
                    raise ValueError("Persistent grants, touchscreen consent and session lifetime require --native")
                result = backend.start()
            else:
                result = backend.start(remember=args.remember, session_seconds=args.session_seconds,
                                       **({"touch": True} if args.touch else {}))
        elif command == "revoke":
            if backend is runtime_mod:
                raise ValueError("Portal grant revocation requires --native")
            result = backend.revoke()
        elif command == "renew":
            if backend is runtime_mod:
                raise ValueError("Portal session renewal requires --native")
            backend.validate_session_seconds(args.seconds)
            current = backend.status()
            result = backend.request({"action": "renew", "generation": args.generation, "seconds": args.seconds,
                                      "control_revision": current["control_revision"]})
        elif command == "stop":
            if backend is runtime_mod:
                raise RuntimeError("Stop closes a native portal session; use --native stop, or logout for a Debian desktop")
            result = backend.request({"action": "stop"})
        elif command == "control":
            if backend is not runtime_mod:
                raise PermissionError(backend.CONTROL_WINDOW_REQUIRED)
            if args.operation != "human-override" and (args.indefinite or args.seconds != 900):
                raise ValueError("Duration applies only to human-override")
            result = runtime_mod.set_control(args.operation, seconds=None if args.indefinite else args.seconds,
                                             human_approved=args.human_approved)
        elif command == "doctor":
            result = backend.doctor() if backend is not runtime_mod else _lazy("client").doctor()
        elif command == "sequence":
            result = _lazy("client").run_sequence(args.path, args.generation, backend=backend)
        else:
            current = backend.status()
            if current["state"] != "running":
                state = current["state"]
                if state == "stopped":
                    raise RuntimeError(f"Desktop is stopped; run '{control_command} start' first")
                if state == "starting":
                    raise RuntimeError(f"Desktop is starting; run '{control_command} start' to wait for readiness")
                raise RuntimeError(f"Desktop is {state}; inspect '{control_command} status' before retrying")
            payload = {"action": command, "generation": current["generation"],
                       "control_revision": current["control_revision"]}
            wait_title = getattr(args, "wait_window", None)
            baseline = None
            exclude_titles = getattr(args, "exclude_titles", None)
            stable_seconds = getattr(args, "stable_seconds", 0)
            if command in ("exec", "open", "wait"):
                if command != "wait" and wait_title is None and (exclude_titles or stable_seconds):
                    raise ValueError("Window filters and stability require --wait-window")
                if command == "wait" or wait_title is not None:
                    _lazy("client").validate_window_wait_options(timeout=args.timeout, exclude_titles=exclude_titles,
                                                                  stable_seconds=stable_seconds)
            if wait_title is not None:
                if not wait_title or len(wait_title) > 512:
                    raise ValueError("Window title must be a nonempty string of at most 512 characters")
                if not 0 < args.timeout <= 120:
                    raise ValueError("Wait timeout must be greater than zero and at most 120 seconds")
                try:
                    inventory = backend.request({"action": "windows", "generation": current["generation"]})
                except RuntimeError as exc:
                    baseline = {"complete": False, "observed_window_ids": None, "detail": str(exc)[:500]}
                else:
                    if inventory.get("generation") != current["generation"]:
                        raise RuntimeError("Desktop session changed before application launch; inspect status")
                    unavailable = inventory.get("coverage") == "unavailable"
                    baseline = {"complete": inventory.get("truncated") is False and not unavailable,
                                "observed_window_ids": None if unavailable else [item["id"] for item in inventory["windows"]]}
                    if unavailable:
                        baseline["detail"] = inventory.get("detail", "Window inventory unavailable")
                latest = backend.status()
                if latest.get("state") != "running" or latest.get("generation") != current["generation"]:
                    raise RuntimeError("Desktop session changed before application launch; inspect status")
                if latest.get("control_revision") != current["control_revision"]:
                    raise RuntimeError("Desktop control changed before application launch; inspect status")
            if command == "smoke":
                if backend is not runtime_mod:
                    raise RuntimeError("The GTK XRDP smoke check requires a managed Debian desktop")
                from desktop.smoke import run_smoke_check
                result = run_smoke_check(current["generation"])
            elif command == "windows":
                result = backend.request(payload)
            elif command == "inspect":
                if args.root is not None and args.generation is None:
                    raise ValueError("Scoped inspection requires --generation from the observation")
                result = backend.request({**payload, "generation": args.generation or current["generation"],
                    **{name: getattr(args, name) for name in ("pid", "name", "role", "root")}})
            elif command == "wait-element":
                result = _lazy("client").wait_for_element(args.generation, backend=backend,
                    **{name: getattr(args, name) for name in ("pid", "name", "role", "state", "text", "timeout", "root")})
            elif command == "launch-status":
                result = backend.request({**payload, "launch": args.launch, "generation": args.generation})
            elif command == "wait":
                result = _lazy("client").wait_for_window(args.generation or current["generation"], backend=backend,
                    exclude_titles=exclude_titles, stable_seconds=stable_seconds,
                    **{name: getattr(args, name) for name in ("window", "title", "pid", "condition", "timeout")})
            elif command == "screenshot":
                from desktop.observations import validate_capture_max_age
                client_mod = _lazy("client")
                validate_capture_max_age(args.max_age_seconds)
                if args.preview_width is not None:
                    from desktop.capture_preview import validate_width, with_preview
                    validate_width(args.preview_width)
                if args.max_age_seconds != 60:
                    payload["max_age_seconds"] = args.max_age_seconds
                if args.crop is not None:
                    payload["crop"] = args.crop
                    client_mod.validate_capture_crop(payload, backend=backend)
                if args.next_frame and backend is runtime_mod:
                    raise ValueError("Subsequent-frame capture requires --native")
                payload["output"] = str(Path(args.output).absolute()) if args.output else client_mod.artifact_path()
                payload["window"] = args.window
                payload["active_window"] = args.active_window
                if args.require_active:
                    if backend is not runtime_mod:
                        raise ValueError("--require-active requires the Debian desktop backend")
                    if args.window is None:
                        raise ValueError("--require-active requires --window")
                    if "safe-window-capture" in current.get("capabilities", []):
                        payload["require_active"] = True
                    else:
                        # Older supervisors lack require_active and raise captured windows.
                        # Check the active window before issuing screenshot.
                        expected_window = runtime_mod.normalize_window_id(args.window)
                        listed = backend.request({"action": "windows", "generation": current["generation"]})
                        active_window = listed.get("active_window")
                        if active_window != expected_window:
                            raise DesktopRequestError({
                                "issue": "window_not_active",
                                "active_window": active_window,
                                "effect": "none",
                                "error": (
                                    "The selected window is not active. No capture was made. "
                                    "Check who is using the desktop, then focus it with `basaltw desktop window focus`."
                                ),
                            })
                if args.next_frame:
                    payload["next_frame"] = True
                capture_started = time.monotonic_ns()
                result = client_mod.send_action(payload, backend=backend)
                capture_ms = (time.monotonic_ns() - capture_started) / 1e6
                if args.compact:
                    from desktop.observations import compact_capture
                    result = compact_capture(result)
                result = {**result, "timing": {"capture_round_trip_ms": capture_ms}}
                if args.preview_width is not None:
                    result = with_preview(result, args.preview_width)
            else:
                client_mod = _lazy("client")
                if command == "exec":
                    payload["argv"] = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
                    payload["cwd"] = str(Path.cwd())
                elif command == "open":
                    path = Path(args.path).absolute()
                    validate_filesystem_path(str(path), must_exist=True)
                    payload.update(action="exec", argv=["xdg-open", str(path.parent if args.reveal else path)], cwd=str(Path.cwd()))
                elif command == "window":
                    payload.update({name: getattr(args, name) for name in
                                    ("generation", "identity", "window", "operation", "x", "y", "width", "height")})
                elif command == "element":
                    payload.update({name: getattr(args, name) for name in
                                    ("generation", "operation", "ref", "action_name", "text")})
                elif command == "input":
                    generation, geometry, observation_id = args.generation, args.geometry, args.observation
                    if input_capture is not None:
                        from desktop.coordinates import validate_capture_context
                        capture, _, _ = validate_capture_context(input_capture, current, stage="bind_observation")
                        generation = capture["generation"]
                        geometry = capture["geometry"]
                        observation_id = capture["observation_id"]
                    if observation_id is not None:
                        if "observation-input" not in current.get("input_capabilities", []):
                            raise RuntimeError("Helper does not support observation-bound input; refresh and restart the helper")
                        payload["observation_id"] = observation_id
                    if args.observe_task is not None:
                        task_timeout = 10 if args.task_timeout is None else args.task_timeout
                        client_mod.validate_followup_task(args.observe_task, task_timeout, generation, backend=backend)
                    if args.observe_process is not None:
                        process_timeout = 10 if args.process_timeout is None else args.process_timeout
                        processes = client_mod.validate_followup_processes(args.observe_process, process_timeout)
                    observation_window = client_mod.validate_followup_window(args.observe_window, backend=backend)
                    observation_output = None
                    if args.observe:
                        if args.preview_width is not None:
                            from desktop.capture_preview import validate_width
                            validate_width(args.preview_width)
                        observation_output = str(Path(args.output).absolute()) if args.output else client_mod.artifact_path()
                        client_mod.validate_capture_output(observation_output, backend=backend)
                    payload.update(generation=generation, geometry=geometry,
                                   **{name: getattr(args, name) for name in ("kind", "key", "text", "x", "y", "button")})
                    if args.dx is not None:
                        payload["dx"] = args.dx
                    if args.dy is not None:
                        payload["dy"] = args.dy
                    if args.frames is not None:
                        from desktop.pointer_gestures import MAX_PLAN_BYTES
                        from lib.atomic_io import read_json_file
                        validate_filesystem_path(args.frames, must_exist=True)
                        payload["frames"] = read_json_file(args.frames, max_bytes=MAX_PLAN_BYTES)
                    payload["codes"] = getattr(args, "codes", None)
                    client_mod.validate_keycodes(payload)
                    payload["delay_ms"] = (10 if backend is not runtime_mod and args.kind == "text" and args.delay_ms is None else args.delay_ms)
                    client_mod.validate_text_delay(payload)
                    if args.hold_ms is not None:
                        payload["hold_ms"] = args.hold_ms
                    client_mod.validate_hold(payload)
                    payload.update({name: getattr(args, name) for name in ("to_x", "to_y", "duration_ms")})
                    client_mod.validate_drag(payload)
                    if args.hold_ms is not None and backend is runtime_mod:
                        raise ValueError("Hold duration requires --native")
                result = client_mod.send_action(payload, backend=backend)
                if command == "input":
                    result = confirm_input_completion(result)
                    if not result.get("error") and result.get("ok") is not False:
                        if args.observe:
                            settle_ms = 120 if args.settle_ms is None else args.settle_ms
                            result = client_mod.observe_after_input(result, payload, observation_output,
                                                                    settle_ms=settle_ms, backend=backend, window=observation_window)
                            if args.preview_width is not None:
                                from desktop.capture_preview import with_preview
                                result = with_preview(result, args.preview_width, followup=True)
                        elif args.observe_task is not None:
                            result = client_mod.observe_task_after_input(result, args.observe_task, timeout=task_timeout)
                        elif args.observe_process is not None:
                            result = client_mod.observe_processes_after_input(result, processes, timeout=process_timeout)
                if wait_title:
                    result["window_baseline"] = baseline
                    try:
                        observed = client_mod.wait_for_window(current["generation"], title=wait_title, backend=backend,
                                                              timeout=args.timeout, launch=result["launch"],
                                                              exclude_titles=exclude_titles, stable_seconds=stable_seconds)
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                        result["error"] = str(exc)  # Preserve launch identity for inspection after timeout.
                        result["issue"] = getattr(exc, "receipt", {}).get("issue", exception_issue(exc))
                    else:
                        previous = set(baseline["observed_window_ids"]) if baseline["complete"] else None
                        result.update(windows=observed["windows"], launch_status=observed["launch_status"],
                                      existing_window_ids=([item["id"] for item in observed["windows"] if item["id"] in previous]
                                                           if previous is not None else None),
                                      window_association="title substring; inspect PID/class before acting")
        if command in {"screenshot", "sequence", "input"}:
            result = _capture_artifacts(command, result)
        else:
            result = _evidence_artifacts(args, result)
        result = _desktop_result(command, result)
        if getattr(args, "save_output", False):
            from desktop.observations import save_observation
            try:
                summary = save_observation(result)
                result = {**summary, "output_truncated": True, "artifacts": [
                    artifact("full_result", summary["artifact"], "application/json"), *result.get("artifacts", [])]}
            except (OSError, ValueError, RuntimeError) as exc:
                result = {**result, "output_save_error": str(exc)}
                if result["ok"]:
                    result.update(issue="artifact_save_failed", stage="save_output",
                                  error="Could not retain the result artifact; inspect receipts before further action")
                    if command == "sequence":
                        result["effect"] = "applied" if any(step["action"] in ("input", "window", "screenshot")
                                                            for step in result["timings"]) else "none"
                    result = _desktop_result(command, result)
        return write_result(result)
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        result = getattr(exc, "receipt", {"error": str(exc)})
        if args.desktop_command == "handoff" and backend is runtime_mod:
            result = {**result, "backend": "debian-xrdp", "permission_changed": False}
            if "Shared desktop is not configured" in str(exc):
                result["hint"] = "On CachyOS/KDE use 'basaltw desktop --native handoff' from the local graphical session. Opening the window does not transfer ownership or change permission."
            elif "Unknown desktop action" in str(exc):
                result["hint"] = "This XRDP supervisor predates the dedicated handoff action. Use the Shared Desktop Control launcher; refresh the supervisor at a safe logout checkpoint."
        if args.desktop_command == "input" and "input_delivery" not in result:
            from desktop.receipts import input_failure
            result = {**input_failure(exc, {"generation": args.generation}, stage="before-input"), **result}
        issue = "invalid_input" if isinstance(exc, FileNotFoundError) and args.desktop_command in {"map-point", "sequence"} else exception_issue(exc)
        if isinstance(exc, DesktopRequestError):
            issue = result.get("issue", "desktop_operation_failed")
        if command == "handoff" and result.get("hint"):
            issue = "desktop_unavailable"
        if args.desktop_command in _MUTATIONS and issue == "invalid_input":
            result = {**result, "stage": "validation", "effect": "none"}
        return write_result(_desktop_result(args.desktop_command, result, issue=issue))
