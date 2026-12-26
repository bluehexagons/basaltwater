"""Play repository-owned encounters, preserving the game's native evidence."""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import tempfile

from lib.atomic_io import parse_json, read_json_file, read_regular_file
from lib.project_tests.checkouts import CATALOG, contents, environment, file_hash, group, tree_hash
from lib.project_tests.queue import logged, publish


def recipes(path: Path, selected: list[str]) -> dict:
    data = read_json_file(str(path))
    if (not isinstance(data, dict) or set(data) != {"version", "cases"} or type(data["version"]) is not int
            or data["version"] != 1 or not isinstance(data["cases"], dict)):
        raise ValueError("Expected version 1 encounters with a cases object")
    cases = data["cases"]
    if not 1 <= len(cases) <= 32 or len(set(selected)) != len(selected) or not set(selected) <= cases.keys():
        raise ValueError("Select known cases from a suite of 1 to 32 encounters")
    for name, case in cases.items():
        if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name) or not isinstance(case, dict)
                or set(case) - {"encounter", "players", "difficulty", "steps", "capture", "expect"}
                or not isinstance(case.get("encounter"), str) or not case["encounter"]
                or not isinstance(case.get("players"), list) or not 1 <= len(case["players"]) <= 2
                or case.get("difficulty") not in ("easy", "normal", "hard")
                or case.get("expect") not in ("won", "lost", "active")
                or not isinstance(case.get("steps"), list) or not isinstance(case.get("capture", True), bool)):
            raise ValueError(f"Invalid encounter recipe {name!r}")
    return {name: {"capture": True, **cases[name]} for name in selected or cases}


@contextmanager
def catalogs(source: Path, locale: str | None, env: dict):
    if not locale:
        yield None
        return
    if not re.fullmatch("[a-z]{2}(-[a-z]{2})?", locale):
        raise ValueError("Use a catalog locale such as en or pt-br")
    with tempfile.TemporaryDirectory(prefix="basaltwater-catalog-") as tmp:
        root = Path(tmp)
        for language in {"en", locale}:
            filename = language + ".ftl"
            (root / filename).write_bytes(read_regular_file(str(source / filename), max_bytes=4 * 1024**2))
        # Redirect only the worker's catalog import. No source JS from the
        # translation checkout runs, and the installed dependency stays intact.
        hook = root / "preview.mjs"
        hook.write_text("""
import { registerHooks } from 'node:module';
import { writeFileSync } from 'node:fs';
registerHooks({
  resolve(specifier, context, next) {
    if (specifier === '@bluehexagons/antistatic-translations' &&
        context.parentURL?.endsWith('/utils/i18n.js')) {
      writeFileSync(new URL('./used', import.meta.url), 'yes');
      return { shortCircuit: true, url: new URL('./catalog.mjs', import.meta.url).href };
    }
    return next(specifier, context);
  }
});
""")
        (root / "catalog.mjs").write_text("export const translationsDir = import.meta.dirname;\n")
        env["NODE_OPTIONS"] = (env.get("NODE_OPTIONS", "") + " --import=" + hook.as_uri()).strip()
        env["ANTISTATIC_HEADLESS_LOCALE"] = locale
        yield root


def play(directory: Path, name: str, case: dict, checkouts: dict, env: dict, preview: Path | None,
         compile_game: bool) -> dict:
    output = directory / name
    animator, game = checkouts["animator"], checkouts["game"]
    command = [animator["node"], "scripts/play.mjs", "encounter", "-", "--game", game["path"],
               "--out", str(output)]
    if not compile_game:
        command.append("--no-compile")
    if preview:
        (preview / "used").unlink(missing_ok=True)
    log_path = directory / (name + ".log")
    result = {"name": name, "expect": case["expect"], "directory": str(output), "log": str(log_path)}
    code = logged(command, log_path, cwd=Path(animator["path"]), env=env,
                  input_data=json.dumps(case).encode(), timeout=900)
    result["exit_code"] = code
    report = read_json_file(str(output / "run.json"))
    transcript = output / "transcript.ndjson"
    with transcript.open("rb") as stream:
        provenance = parse_json(stream.readline(1024 * 1024))["ready"]["reproduction"]
    if provenance["revision"] != game["commit"] or provenance["dataPolicy"] != "isolated":
        raise ValueError("Playback revision or isolated profile did not match")
    result.update(transcript=str(transcript), reproduction=provenance, outcome=report["outcome"],
                  frame=report["frame"], progress=report["progress"])
    if case["capture"]:
        capture = output / "battle.png"
        metadata = read_json_file(str(capture) + ".capture.json")
        result.update(capture=str(capture), sha256=file_hash(capture),
                      renderer=metadata["result"]["renderer"]["renderer"])
    if preview:
        locale = env["ANTISTATIC_HEADLESS_LOCALE"]
        engine = output / "transcript.ndjson.stdout.log"
        with engine.open(encoding="utf-8", errors="replace") as stream:
            loaded = any(line.rstrip().split(", ")[0] == f"Locales: {locale}" for line in stream)
        if not loaded or not (preview / "used").exists():
            raise ValueError(f"The game did not activate the draft catalog {locale}")
    result["passed"] = (code == 0 and report["ok"] is True and report["scenario"] == case
                        and report["outcome"] == case["expect"] and report["progress"]["id"] == case["encounter"])
    return result


def run(directory: Path, row: dict, history: list[dict], args) -> dict:
    selection = group(row["game"], args.animator, args.translations)
    checkouts = selection["checkouts"]
    game = Path(row["game"])
    if not checkouts["game"]["installed_catalog"]:
        raise ValueError("Install the locked game dependencies first")
    for info in checkouts.values():
        info["source"] = tree_hash(Path(info["path"]))
    cases = recipes(game / "basaltwater-encounters.json", args.case)
    env = environment(checkouts["game"])
    results = []
    publish(row, **selection, cases=results, draft_locale=args.draft_locale)
    with catalogs(Path(checkouts["translations"]["path"]), args.draft_locale, env) as preview:
        catalog = preview or game / "node_modules" / CATALOG
        publish(row, catalog_hash=contents(catalog, [p.name for p in catalog.glob("*.ftl")]))
        prepared = False
        for name, case in cases.items():
            try:
                result = play(directory, name, case, checkouts, env, preview, not prepared)
                prepared = True
            except (OSError, KeyError, TypeError, ValueError) as exc:
                result = {"name": name, "passed": False, "error": str(exc), "log": str(directory / (name + ".log"))}
            results.append(result)
            publish(row, cases=results)
    if any(tree_hash(Path(info["path"])) != info["source"] for info in checkouts.values()):
        raise ValueError("Checkout contents changed during playback")
    return {"state": "passed" if all(r["passed"] for r in results) else "failed"}
