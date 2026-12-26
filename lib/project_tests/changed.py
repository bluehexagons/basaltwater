"""Run Antistatic's existing impact planner and gate under the shared lease."""

from __future__ import annotations

from pathlib import Path
import shutil
import time

from lib.project_tests.checkouts import environment, file_hash, git, inputs, inspect_checkout
from lib.project_tests.queue import logged, publish
from lib.validation import validate_filesystem_path, validate_no_control_characters


def command(game: Path, base: str | None, paths: list[str]) -> list[str]:
    argv = ["npm", "run", "--silent", "test:changed", "--"]
    if paths:
        for path in paths:
            validate_filesystem_path(path)
            if path.startswith("-") or Path(path).is_absolute() or ".." in Path(path).parts:
                raise ValueError("Use a repository-relative --path")
            argv.extend(["--path", path])
    else:
        if base is None:
            # Only the current branch's upstream counts, including in a linked checkout.
            try:
                base = git(game, "rev-parse", "--symbolic-full-name", "@{upstream}")
            except ValueError:
                base = "origin/main"
        validate_no_control_characters(base, "Git base")
        resolved = git(game, "rev-parse", "--verify", "--end-of-options", base + "^{commit}")
        argv.extend(["--base", resolved])
    return argv


def reusable(previous: dict, row: dict, reuse: bool) -> bool:
    if (previous["kind"] != "changed" or previous["state"] != "passed"
            or previous.get("boot") != row["boot"] or previous.get("inputs") != row["inputs"]
            or previous.get("plan_hash") != row["plan_hash"] or previous.get("exit_code") != 0):
        return False
    elapsed = time.time() - previous["finished"]
    if not 0 <= elapsed <= 3600 or (not reuse and previous["finished"] < row["created"]):
        return False
    directory = Path(previous["report"]).parent
    evidence = previous.get("evidence", {})
    return ("gate.log" in evidence and set(evidence) <= {"gate.log", "gate.json"}
            and all((directory / name).is_file() and file_hash(directory / name) == value
                    for name, value in evidence.items()))


def run(directory: Path, row: dict, history: list[dict], args) -> dict:
    game = Path(row["game"])
    info = inspect_checkout(game, "game")
    env = environment(info)
    argv = command(game, args.base, args.path)
    plan = directory / "plan.log"
    key = inputs(game, info, argv, env)
    publish(row, checkout=info, inputs=key, plan=str(plan))
    code = logged([*argv, "--list"], plan, cwd=game, env=env, timeout=120)
    if code:
        return {"state": "failed", "exit_code": code, "error": f"Planning failed. See {plan}"}
    publish(row, plan_hash=file_hash(plan))
    if inputs(game, info, argv, env) != key:
        raise ValueError("Inputs changed during planning. Submit a fresh run.")
    for previous in reversed([] if args.fresh else history):
        if reusable(previous, row, args.reuse):
            for name in previous["evidence"]:
                shutil.copyfile(Path(previous["report"]).parent / name, directory / name)
            return {"state": "reused", "reused_from": previous["id"], "exit_code": 0,
                    "evidence": previous["evidence"]}
    report = directory / "gate.json"
    code = logged([*argv, "--report", str(report)], directory / "gate.log", cwd=game, env=env, timeout=7200)
    evidence = {p.name: file_hash(p) for p in (directory / "gate.log", report) if p.is_file()}
    result = {"state": "failed" if code else "passed", "exit_code": code, "evidence": evidence}
    if inputs(game, info, argv, env) != key:
        result.update(state="failed", error="Inputs changed during the gate. Results cannot be reused.")
    return result
