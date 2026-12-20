"""Exercise documentation links without fetching upstream URLs or running examples."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.check_agent_skills import audit
from scripts.check_doc_links import REPOSITORY_DOC_URL, check_links


class DocumentationLinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def write(self, path: str, text: str) -> None:
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8")

    def test_valid_guides_skill_resources_and_heading_variants(self) -> None:
        self.write("docs/guide.md", "# Guide\n## Install `tool` & sign in\n## Repeat\n## Repeat\n<a id='manual-anchor'></a>\n")
        self.write("docs/file name.md", "# Encoded path\n")
        self.write("common/agent_skills/task/references/workflow.md", "# Workflow\n")
        self.write("common/agent_skills/task/SKILL.md", "[resource](references/workflow.md#workflow)\n")
        self.write("README.md", "\n".join([
            "[install](docs/guide.md#install-tool--sign-in)",
            "[duplicate](docs/guide.md#repeat-1)",
            "[manual](docs/guide.md#manual-anchor)",
            "[encoded](docs/file%20name.md#encoded-path)",
            "[angle](<docs/file name.md> \"Guide\")",
            "[directory](docs/)",
            f"[packaged guide]({REPOSITORY_DOC_URL}docs/guide.md#guide)",
            "[reference][guide]",
            "[guide]: docs/guide.md#guide",
        ]))
        with patch("subprocess.run", side_effect=AssertionError("No examples should execute")):
            self.assertEqual(check_links(self.root), [])

    def test_broken_file_anchor_and_reference_have_original_line_numbers(self) -> None:
        self.write("docs/guide.md", "# Install and sign in\n")
        self.write("README.md", "```bash\n[example](ignored.md)\n```\n"
                   "[missing](docs/missing.md)\n[old](docs/guide.md#install-the-panel)\n"
                   "[reference]: docs/gone.md\n")
        errors = check_links(self.root)
        self.assertEqual(len(errors), 3)
        self.assertIn("README.md:4: missing local path", errors[0])
        self.assertIn("README.md:5: missing heading or anchor", errors[1])
        self.assertIn("README.md:6: missing local path", errors[2])

    def test_examples_comments_and_external_artifacts_are_not_local_links(self) -> None:
        self.write("README.md", "\n".join([
            "~~~markdown", "[example](missing.md)", "~~~",
            "```markdown", "## Not an anchor", "[example](missing.md)", "```",
            "`![example](/absolute/path.png)`",
            "<!-- [old](missing.md) -->",
            "[upstream](https://example.org/guide.md#anything)",
            "[artifact](/absolute/capture.png)",
        ]))
        self.assertEqual(check_links(self.root), [])
        self.write("docs/guide.md", "[invalid](../README.md#not-an-anchor)\n")
        self.assertEqual(len(check_links(self.root)), 1)

    def test_skill_reference_and_repository_url_anchors_are_checked(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        self.write("common/agent_skills/task/SKILL.md",
                   "[missing](references/missing.md)\n"
                   f"[stale]({REPOSITORY_DOC_URL}docs/guide.md#old)\n")
        errors = check_links(self.root)
        self.assertEqual(len(errors), 2)
        self.assertTrue(all("common/agent_skills/task/SKILL.md:" in error for error in errors))

    def test_discovery_metadata_and_nested_offline_navigation(self) -> None:
        root = "common/agent_skills"
        header = "---\nname: task\ndescription: Run a task\nmetadata:\n  managed-by: basaltwater\n---\n"
        body = "[Read\nthis](references/first.md)\n"
        self.write(f"{root}/task/SKILL.md", header + body)
        self.write(f"{root}/task/references/first.md", "[next](more/step%202.MD#guide)")
        self.write(f"{root}/task/references/more/step 2.MD", "# Guide\n[back](../first.md)\nλ")
        report = audit(self.root / root)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["entrypoint_bytes"], (self.root / root / "task/SKILL.md").stat().st_size)
        self.assertEqual(report["reference_bytes"], sum(p.stat().st_size for p in
                         (self.root / root / "task/references").rglob("*") if p.is_file()))
        self.write(f"{root}/task/SKILL.md", header + "```md\n" + body + "```\n")
        errors = audit(self.root / root)["errors"]
        self.assertEqual(len(errors), 2)
        self.assertTrue(all("unreachable" in error for error in errors))
        self.write(f"{root}/task/SKILL.md", "---\nname: other\n---\n" + body + "managed-by: basaltwater\n")
        self.write(f"{root}/other/references/empty.md", "")
        broken = audit(self.root / root)
        self.assertFalse(broken["ok"])
        self.assertEqual(len(broken["errors"]), 4)
        self.assertIn("missing SKILL.md", broken["errors"][0])

    def test_skill_audit_ignores_discovery_fields_in_markdown_examples(self) -> None:
        sample = "```yaml\nname: task\ndescription: Example\nmetadata:\n  managed-by: basaltwater\n```\n---\nBody\n"
        for boundary in ("---\n", "---  \n", "...\n", ""):
            with self.subTest(boundary=boundary):
                self.write("task/SKILL.md", "---\n" + boundary + sample)
                self.assertFalse(audit(self.root)["ok"])

    def test_multiline_label_reports_start_of_link(self) -> None:
        self.write("README.md", "See [broken\nreference](missing.md)\n")
        self.assertEqual(check_links(self.root), ["README.md:1: missing local path: missing.md"])

    def test_web_config_guide_links_are_checked(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        self.write("web/config/tunnel.md", "[guide](../../docs/guide.md#obsolete)\n")
        self.assertEqual(check_links(self.root), [
            "web/config/tunnel.md:1: missing heading or anchor: ../../docs/guide.md#obsolete",
        ])

    def test_guided_walkthrough_is_one_hop_and_its_bytes_are_counted_once(self) -> None:
        header = "---\nname: task\ndescription: Run a task\nmetadata:\n  managed-by: basaltwater\n---\n"
        self.write("task/SKILL.md", header + "[details](references/steps.md)")
        self.write("task/references/steps.md", "Steps")
        self.assertEqual(audit(self.root)["skills"][0]["guided_extra_bytes"], 0)
        self.write("task/references/steps.md", "[example](guided.md)")
        self.write("task/references/guided.md", "  \n")
        self.assertEqual(audit(self.root)["errors"], [
            "task/references/guided.md: empty walkthrough",
            "task/SKILL.md: link directly to references/guided.md",
        ])
        self.write("task/SKILL.md", header + "[details](references/steps.md) [guided](references/guided.md#steps)")
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline):
                example = newline.join(("# Steps", "Try α then β.", "")).encode("utf-8")
                (self.root / "task/references/guided.md").write_bytes(example)
                result = audit(self.root)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["skills"][0]["guided_extra_bytes"], len(example))
                self.assertEqual(result["reference_bytes"], len(example) + len(b"[example](guided.md)"))


if __name__ == "__main__":
    unittest.main()
