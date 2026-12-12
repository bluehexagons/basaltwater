"""Bounded publishing build observation and GitHub workflow normalization."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from lib.atomic_io import write_json_atomic
from lib.publishing_build_reports import REPORT
from lib.publishing_build_status import BuildSource, PublishingBuildStatus, _completed_build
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

    def test_workflow_filter_validates_before_requesting_and_uses_literal_filename(self):
        with patch("lib.publishing_github._metadata", return_value={"workflow_runs": []}) as metadata:
            with self.assertRaises(ValueError):
                recent_workflow_runs(Path("/unused"), "team/game", private=True, workflow="../release.yml")
            metadata.assert_not_called()
            recent_workflow_runs(Path("/unused"), "team/game", private=False, workflow="Release-web.yaml")
        metadata.assert_called_once_with("/repos/team/game/actions/workflows/Release-web.yaml/runs?per_page=5", "", timeout=8)

    def test_bad_completion_record_does_not_hide_a_current_builder_job(self):
        stamp = time.time()
        job = {"schema": 1, "job": "1" * 32, "stream": "game-web", "version": "v2",
               "state": "building", "started": stamp, "updated": stamp}
        with tempfile.TemporaryDirectory() as directory:
            write_json_atomic(str(Path(directory) / REPORT), job)
            write_json_atomic(str(Path(directory) / "publishing-archive.json"), {})
            data = _completed_build(BuildSource("archive", directory))
        self.assertEqual(data["job"], job)
        self.assertEqual(data["version"], "")
        self.assertIn("completion record is invalid", data["completion_error"])

    def test_provider_backoff_does_not_delay_completed_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            monitor = PublishingBuildStatus(Path(directory))
            github = BuildSource("github", "team/game")
            source = BuildSource("archive", directory)
            observed = threading.Event()
            collect = monitor._collect

            def refresh(kind, sources):
                collect(kind, sources)
                observed.set()

            with patch("lib.publishing_build_status.recent_workflow_runs",
                       side_effect=GitHubRetry("rate-limited", retry_at=time.time() + 600)) as request:
                monitor._observe(github)
                with patch.object(monitor, "_collect", side_effect=refresh):
                    monitor.request([github, source])
                    self.assertTrue(observed.wait(2))
                request.assert_called_once()
            self.assertIn(source, monitor.readings())

    def test_single_project_check_keeps_other_build_observations(self):
        monitor = PublishingBuildStatus(Path("/example"))
        sources = [BuildSource("local", "/one"), BuildSource("archive", "/two")]
        with patch("lib.publishing_build_status._completed_build", return_value={"version": "v1"}):
            for source in sources:
                monitor._observe(source)
        monitor.request([sources[0]], partial=True)
        self.assertEqual(set(monitor.readings()), set(sources))
        monitor.request([sources[0]])
        self.assertEqual(set(monitor.readings()), {sources[0]})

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
