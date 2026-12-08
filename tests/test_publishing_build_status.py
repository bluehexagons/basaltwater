"""Bounded publishing build observation and GitHub workflow normalization."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from lib.publishing_build_status import BuildSource, PublishingBuildStatus
from lib.publishing_github import GitHubRetry, recent_workflow_runs


class PublishingBuildStatusTests(unittest.TestCase):
    def test_github_runs_use_ids_and_do_not_trust_provider_links(self):
        run = {"id": 41, "run_number": 21, "name": "Release", "head_branch": "v2", "status": "completed",
               "conclusion": "success", "updated_at": "2026-01-02T03:04:05Z", "html_url": "https://example.invalid"}
        with patch("lib.publishing_github._metadata",
                   return_value={"workflow_runs": [run, {**run, "id": True}, {**run, "name": "a\nb"}]}) as metadata:
            result = recent_workflow_runs(Path("/unused"), "team/game", private=False)
        metadata.assert_called_once_with("/repos/team/game/actions/runs?per_page=5", "", timeout=8)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0] | {"updated": 0},
                         {"name": "Release", "ref": "v2", "number": 21, "state": "success",
                          "updated": 0, "url": "https://github.com/team/game/actions/runs/41"})

    def test_refresh_deduplicates_observations_and_keeps_last_good_result(self):
        with tempfile.TemporaryDirectory() as home:
            monitor = PublishingBuildStatus(Path(home))
            source = BuildSource("github", "team/game")
            runs = [{"name": "Build"}]
            started = threading.Event()
            release = threading.Event()
            finished = threading.Event()

            def fetch(*args, **kwargs):
                started.set()
                self.assertTrue(release.wait(2))
                return runs

            collect = monitor._collect

            def observed(*args):
                try:
                    collect(*args)
                finally:
                    finished.set()

            with patch("lib.publishing_build_status.recent_workflow_runs", side_effect=fetch) as request, \
                    patch.object(monitor, "_collect", side_effect=observed):
                monitor.request([source, source])
                self.assertTrue(started.wait(2))
                monitor.request([source])
                self.assertEqual(monitor.readings(), {})
                release.set()
                self.assertTrue(finished.wait(2))
                monitor.request([source])
            request.assert_called_once()
            observation = monitor.readings()[source]
            self.assertEqual(observation["data"], {"runs": runs})
            with patch("lib.publishing_build_status.recent_workflow_runs", side_effect=GitHubRetry("offline")):
                monitor._observe(source)
            stale = monitor.readings()[source]
            self.assertEqual(stale["data"], observation["data"])
            self.assertEqual(stale["observed"], observation["observed"])
            self.assertTrue(stale["error"])
