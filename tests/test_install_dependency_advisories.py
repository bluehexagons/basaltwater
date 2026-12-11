"""Offline checks of the release set and advisory handling used in CI."""

from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch

from packaging.version import Version

from scripts.check_dependency_advisories import advisories, releases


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
            self.assertEqual(advisories("example", Version("1.0")), ["active"])
        del record["vulnerabilities"]
        with patch("scripts.check_dependency_advisories.urlopen", return_value=io.BytesIO(json.dumps(record).encode())):
            with self.assertRaises(KeyError):
                advisories("example", Version("1.0"))
