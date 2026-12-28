"""Run bounded, project-defined page acceptance checks in fresh Chromium contexts."""

from __future__ import annotations

from pathlib import Path
import re

from lib.agent.game_profile import run_in_chromium, trusted_url
from lib.atomic_io import read_json_file
from lib.tool_results import failure, write_result
from lib.validation import validate_filesystem_path, validate_no_control_characters

_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
_KEYS = ("Tab", "Shift+Tab", "Enter", "Escape", "Space", "Home", "End",
         "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight")


def add_check_arguments(parser):
    parser.add_argument("url", help="Trusted HTTPS or loopback HTTP page")
    parser.add_argument("--context", choices=("managed", "project"), default="managed")
    parser.add_argument("--project", help="Trusted Playwright project directory for --context project")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--plan", metavar="FILE.json", help="Run reviewed clicks and keys from this plan on disposable data")
    sources.add_argument("--ready", help="Wait for this CSS selector without running any actions")
    parser.add_argument("--case", help="Only run this named case from the plan")
    parser.add_argument("--wait", type=int, default=5, metavar="SECONDS", help="Per-step timeout (1–15)")
    parser.add_argument("--build", help="Public build label")
    parser.add_argument("--json", action="store_true", help="Emit one JSON result (default)")


def _selector(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError("Use nonempty CSS selectors of up to 256 characters.")
    validate_no_control_characters(value, "CSS selector")


def validate_plan(plan, selected=None):
    if (not isinstance(plan, dict) or plan.keys() - {"version", "cases", "widths"}
            or type(plan.get("version")) is not int or plan["version"] != 1):
        raise ValueError("Use a version 1 plan with cases and optional widths.")
    widths = plan.get("widths", [320, 1280])
    if (not isinstance(widths, list) or not 1 <= len(widths) <= 4
            or any(type(w) is not int or not 280 <= w <= 2560 for w in widths)
            or len(set(widths)) != len(widths)):
        raise ValueError("Choose 1–4 different widths in the range 280–2560 CSS pixels.")
    cases = plan.get("cases")
    if not isinstance(cases, list) or not 1 <= len(cases) <= 8:
        raise ValueError("Supply 1–8 cases.")
    names = set()
    for case in cases:
        if (not isinstance(case, dict) or case.keys() - {"name", "ready", "steps"}
                or not isinstance(case.get("name"), str) or not _NAME.fullmatch(case["name"])
                or case["name"] in names):
            raise ValueError("Give each case a unique short public name, a ready selector and optional steps.")
        names.add(case["name"])
        _selector(case.get("ready"))
        steps = case.get("steps", [])
        if not isinstance(steps, list) or len(steps) > 8:
            raise ValueError("A case can have up to 8 steps.")
        for step in steps:
            if (not isinstance(step, dict) or len(step) != 2 or len(step.keys() & {"click", "press"}) != 1
                    or len(step.keys() & {"visible", "hidden", "focused"}) != 1):
                raise ValueError("Each step needs one click or press and one visible, hidden or focused assertion.")
            for operation, value in step.items():
                if operation == "press":
                    if value not in _KEYS:
                        raise ValueError("Use a supported navigation or activation key.")
                else:
                    _selector(value)
    if selected is not None and selected not in names:
        raise ValueError("Choose an existing case from the plan.")
    active = [case for case in cases if selected is None or case["name"] == selected]
    if len(widths) * len(active) > 12:
        raise ValueError("Limit the run to 12 width and case combinations. Use --case to select one.")
    return {"widths": widths, "cases": active}


def run_page_check(args):
    try:
        url = trusted_url(args.url)
        if not 1 <= args.wait <= 15 or args.build is not None and not _NAME.fullmatch(args.build):
            raise ValueError("Use a wait of 1–15 seconds and a short public build name.")
        if args.plan is not None:
            validate_filesystem_path(args.plan, must_exist=True)
            plan = read_json_file(args.plan, max_bytes=32768)
        else:
            if args.case is not None:
                raise ValueError("--case requires --plan.")
            ready = "body" if args.ready is None else args.ready
            plan = {"version": 1, "cases": [{"name": "page", "ready": ready}]}
        options = validate_plan(plan, args.case)
        options.update(url=url, wait=args.wait * 1000)
        script = Path(__file__).with_suffix(".cjs").read_text(encoding="utf-8")
    except (ValueError, OSError) as exc:
        return write_result(failure("invalid_input", str(exc)))
    result = run_in_chromium(args, script, lambda: options, timeout=240,
                             invalid="Check the Playwright context and project.",
                             issue="page_check_failed", error="Review the page findings by case, width and step.")
    result.update(kind="page_check", build=args.build)
    return write_result(result)
