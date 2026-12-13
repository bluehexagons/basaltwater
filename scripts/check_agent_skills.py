#!/usr/bin/env python3
"""Check managed skill discovery and offline navigation. Report source sizes without reading user homes."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

if __package__:
    from .check_doc_links import ROOT, markdown_links
else:
    from check_doc_links import ROOT, markdown_links


def _metadata(entry: Path, text: str) -> list[str]:
    """Check the repository's single-line discovery fields without a YAML dependency."""
    header, separator, body = text.removeprefix("---\n").partition("\n---\n")
    if not text.startswith("---\n") or not separator or not body.strip():
        return ["expected front matter followed by instructions"]
    errors = []
    if re.findall(r"(?m)^name: (.*)$", header) != [entry.parent.name]:
        errors.append("name must match the skill directory")
    descriptions = re.findall(r"(?m)^description: (.*)$", header)
    if len(descriptions) != 1 or not descriptions[0].strip():
        errors.append("expected one single-line description")
    if not re.search(r"(?m)^metadata:\n(?:  .*\n)*?  managed-by: basaltwater$", header):
        errors.append("missing managed-by marker under metadata")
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
        pending = [entry]
        unseen = references.copy()
        while pending:
            source = pending.pop()
            text = source.read_text(encoding="utf-8")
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
