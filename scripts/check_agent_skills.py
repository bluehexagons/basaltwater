#!/usr/bin/env python3
"""Check managed skill discovery and offline navigation. Report source sizes without reading user homes."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.agent_skill_metadata import UNIVERSAL_SKILLS, has_managed_metadata, skill_front_matter
from scripts.check_doc_links import ROOT, markdown_links


def _metadata(entry: Path, text: str) -> list[str]:
    """Check the repository's single-line discovery fields without a YAML dependency."""
    header, body = skill_front_matter(text)
    if not header.strip() or not body.strip():
        return ["expected front matter followed by instructions"]
    errors = []
    if re.findall(r"(?m)^name: (.*)$", header) != [entry.parent.name]:
        errors.append("name must match the skill directory")
    descriptions = re.findall(r"(?m)^description: (.*)$", header)
    if len(descriptions) != 1 or not descriptions[0].strip():
        errors.append("expected one single-line description")
    if not has_managed_metadata(header):
        errors.append("missing managed-by marker under metadata")
    if entry.parent.name in UNIVERSAL_SKILLS:
        invocation = re.findall(r"(?m)^disable-model-invocation[ \t]*:(.*)$", header)
        if invocation and [v.strip() for v in invocation] != ["false"]:
            errors.append("leave implicit invocation enabled for Claude Code")
    return errors


def _interface(path: Path) -> None:
    """Parse our deliberately small, quoted YAML subset. Never load arbitrary YAML."""
    fields = {"interface": {"display_name", "short_description", "default_prompt"},
              "policy": {"allow_implicit_invocation"}}
    groups: dict[str, dict] = {}
    group = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        if "\t" in line:
            raise ValueError("tabs are not supported")
        if not line.strip():
            continue
        if line in ("interface:", "policy:"):
            group = line[:-1]
            if group in groups:
                raise ValueError("duplicate section")
            groups[group] = {}
            continue
        item = re.fullmatch(r"  ([a-z_]+): (.+)", line)
        if not group or not item or item[1] not in fields[group] or item[1] in groups[group]:
            raise ValueError("unexpected or duplicate field")
        key, raw = item.groups()
        if group == "policy":
            if raw not in ("true", "false"):
                raise ValueError("expected boolean invocation policy")
        else:
            if not raw.startswith('"') or not (value := json.loads(raw)).strip() or not value.isprintable():
                raise ValueError(f"expected quoted single-line {key}")
            if key == "short_description" and not 25 <= len(value) <= 64:
                raise ValueError("expected 25–64 character short_description")
            if key == "default_prompt" and not re.search(r"\$" + re.escape(path.parents[1].name) + r"(?![\w-])", value):
                raise ValueError("default_prompt must mention this skill by ID")
        groups[group][key] = raw
    if not {"display_name", "short_description"} <= groups.get("interface", {}).keys():
        raise ValueError("missing interface title or description")
    if groups.get("policy") == {}:
        raise ValueError("empty policy")
    if path.parents[1].name in UNIVERSAL_SKILLS and groups.get("policy", {}).get("allow_implicit_invocation") == "false":
        raise ValueError("leave implicit invocation enabled for Codex")


def _scripts(bundle: Path, documents: list[str]) -> list[str]:
    """Trace script examples and transitive sibling imports without executing them."""
    scripts = {p for p in (bundle / "scripts").rglob("*") if p.is_file()
               and "__pycache__" not in p.parts and p.suffix not in {".pyc", ".pyo"}}
    errors = []
    routes = "\n".join(documents)
    imports = {}
    pending = []
    for path in sorted(scripts):
        name = path.relative_to(bundle).as_posix()
        if re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w./-])", routes):
            pending.append(path)
        if path.suffix != ".py":
            continue
        try:
            tree = ast.parse(path.read_bytes(), filename=name)
        except SyntaxError as exc:
            errors.append(f"{bundle.name}/{name}:{exc.lineno}: {exc.msg}")
            continue
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level <= 1 and node.module:
                modules.add(node.module)
            elif isinstance(node, ast.Import) or (isinstance(node, ast.ImportFrom) and not node.module):
                modules.update(alias.name for alias in node.names)
        imports[path] = {path.parent / f"{name}.py" for name in modules}
    while pending:
        path = pending.pop()
        if path in scripts:
            scripts.remove(path)
            pending.extend(imports.get(path, ()))
    errors.extend(f"{p.relative_to(bundle.parent).as_posix()}: unreachable script" for p in sorted(scripts))
    return errors


def audit(root: Path) -> dict:
    """Trace local reference links from each entrypoint, including nested routes and cycles."""
    root = root.resolve()
    errors = []
    rows = []
    for bundle in sorted(root.iterdir()):
        if not bundle.is_dir() or bundle.name == "__pycache__":
            continue
        entry = bundle / "SKILL.md"
        if not entry.is_file():
            errors.append(f"{bundle.name}: missing SKILL.md")
            continue
        references = {p for p in (bundle / "references").rglob("*") if p.suffix.lower() == ".md" and p.is_file()}
        guided = bundle / "references/guided.md"
        direct_guide = False
        interface = bundle / "agents/openai.yaml"
        if interface.exists():
            try:
                _interface(interface)
            except ValueError as exc:
                errors.append(f"{bundle.name}/agents/openai.yaml: {exc}")
        elif bundle.name in UNIVERSAL_SKILLS:
            errors.append(f"{bundle.name}/agents/openai.yaml: missing interface for shared skill")
        documents = []
        pending = [entry]
        unseen = references.copy()
        while pending:
            source = pending.pop()
            text = source.read_text(encoding="utf-8")
            documents.append(text)
            if source == entry:
                errors.extend(f"{bundle.name}/SKILL.md: {message}" for message in _metadata(entry, text))
            elif source == guided and not text.strip():
                errors.append(f"{bundle.name}/references/guided.md: empty walkthrough")
            for _, target in markdown_links(text):
                link = urlsplit(target)
                if link.scheme or link.netloc or not link.path or link.path.startswith("/"):
                    continue
                path = (source.parent / unquote(link.path)).resolve()
                if source == entry and path == guided:
                    direct_guide = True
                if path in unseen:
                    unseen.remove(path)
                    pending.append(path)
        errors.extend(_scripts(bundle, documents))
        errors.extend(f"{p.relative_to(root).as_posix()}: unreachable from SKILL.md" for p in sorted(unseen))
        if guided in references and guided not in unseen and not direct_guide:
            errors.append(f"{bundle.name}/SKILL.md: link directly to references/guided.md")
        rows.append({"skill": bundle.name, "entrypoint_bytes": entry.stat().st_size,
                     "guided_extra_bytes": guided.stat().st_size if guided in references else 0,
                     "reference_bytes": sum(p.stat().st_size for p in references)})
    if not rows:
        errors.append("no skill entrypoints found")
    result = {"ok": not errors, "schema_version": 1, "errors": errors,
              "entrypoint_bytes": sum(row["entrypoint_bytes"] for row in rows),
              "reference_bytes": sum(row["reference_bytes"] for row in rows),
              "skills": sorted(rows, key=lambda row: -row["entrypoint_bytes"])}
    if errors:
        result.update(issue="invalid_catalog", error=errors[0])
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="include per-skill byte counts, largest entrypoints first")
    args = parser.parse_args()
    try:
        result = audit(ROOT / "common/agent_skills")
    except (OSError, ValueError) as exc:
        result = {"ok": False, "schema_version": 1, "issue": "invalid_catalog",
                  "error": str(exc), "errors": [str(exc)]}
    if args.json:
        print(json.dumps(result))
    elif result["errors"]:
        print("Skill check failed:\n" + "\n".join(result["errors"]))
    else:
        print(f"Skill check passed ({len(result['skills'])} skills, {result['entrypoint_bytes']} entrypoint bytes, "
              f"{result['reference_bytes']} reference bytes)")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
