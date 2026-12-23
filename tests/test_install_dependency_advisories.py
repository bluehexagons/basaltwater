"""Offline checks of the release set and advisory handling used in CI."""

from __future__ import annotations

import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from packaging.version import Version

from scripts.check_dependency_advisories import ACCEPTED_ADVISORIES, advisories, releases


class DependencyAdvisories(unittest.TestCase):
    def test_all_minima_and_resolved_transitives_are_included(self):
        metadata = {
            "build-system": {"requires": ["build-tool>=2"]},
            "project": {
                "name": "sample", "dependencies": ["one>=1,<4"],
                "optional-dependencies": {"device": ["optional>=3; sys_platform == 'win32'"]},
            },
        }
        report = {"version": "1", "install": [
            {"metadata": {"name": name, "version": version}}
            for name, version in (("sample", "1"), ("one", "2"), ("indirect", "5"))
        ]}
        self.assertEqual(releases(metadata, report), {
            ("build-tool", Version("2")), ("one", Version("1")), ("one", Version("2")),
            ("optional", Version("3")), ("indirect", Version("5")),
        })
        metadata["project"]["dependencies"] = ["unbounded"]
        with self.assertRaises(ValueError):
            releases(metadata, report)

    def test_only_active_advisories_are_reported_and_missing_data_fails(self):
        record = {"info": {"name": "Example", "version": "1.0"}, "vulnerabilities": [
            {"id": "old", "withdrawn": "2026-01-01"}, {"id": "active"},
        ]}
        with patch("scripts.check_dependency_advisories.urlopen", return_value=io.BytesIO(json.dumps(record).encode())):
            self.assertEqual(advisories("example", Version("1.0")), (["active"], []))
        del record["vulnerabilities"]
        with patch("scripts.check_dependency_advisories.urlopen", return_value=io.BytesIO(json.dumps(record).encode())):
            with self.assertRaises(KeyError):
                advisories("example", Version("1.0"))

    def test_accepted_advisory_covers_one_release_until_a_fix_is_listed(self):
        def check(version: str, **entry) -> tuple[list[str], list[str]]:
            record = {"info": {"name": "Example", "version": version}, "vulnerabilities": [{"id": "known", **entry}]}
            with (
                patch.dict(ACCEPTED_ADVISORIES, {("example", "1.0", "known"): "unused"}, clear=True),
                patch("scripts.check_dependency_advisories.urlopen", return_value=io.BytesIO(json.dumps(record).encode())),
            ):
                return advisories("example", Version(version))

        self.assertEqual(check("1.0", fixed_in=[]), ([], ["known"]))
        self.assertEqual(check("1.0", fixed_in=["1.1"]), (["known"], []))
        self.assertEqual(check("1.0"), (["known"], []))
        self.assertEqual(check("1.1", fixed_in=[]), (["known"], []))
        self.assertEqual(check("1.0", id="new", fixed_in=[]), (["new"], []))

    def test_accepted_pillow_advisory_matches_repository_use(self):
        root = Path(__file__).resolve().parents[1]
        packages = ("common", "deploy", "desktop", "game", "lib", "plugins", "security", "smb", "sync", "web")
        sources = [*root.glob("*.py"), *(path for name in packages for path in (root / name).rglob("*.py"))]
        users = [str(path.relative_to(root)) for path in sources if "ImageMath" in path.read_text("utf-8")]
        self.assertEqual(users, [], "Review GHSA-rr9w-vmjp-9cg9 before using ImageMath")
