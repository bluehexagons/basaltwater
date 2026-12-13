"""Behavioral checks for evolving project catalogs and cost-aware recommendations."""

from __future__ import annotations

import argparse
import copy
import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from lib.agent_cli import add_agent_subparser, run_agent_command
from lib.agent_models import (
    init_model_policy,
    recommend_agent_model,
    record_model_outcome,
    report_model_outcomes,
    validate_model_policy,
)


class AgentModelsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.repository = Path(self.temporary.name) / "project"
        (self.repository / ".git").mkdir(parents=True)
        primary = patch("lib.agent_models.primary_agent_repository", return_value=str(self.repository))
        primary.start()
        self.addCleanup(primary.stop)
        clock = patch("lib.agent_models.datetime")
        clock.start().now.return_value = datetime(2026, 10, 9, tzinfo=timezone.utc)
        self.addCleanup(clock.stop)
        init_model_policy(str(self.repository))
        self.policy_path = self.repository / ".basaltwater/agent-models.json"
        # Catalog-review updates must not move fixture prices into the future
        # relative to this suite's fixed clock. Age behavior is exercised below.
        policy = self._policy()
        for model in policy["models"]:
            model["verified_on"] = "2026-10-09"
        self._write(self.policy_path, policy)
        self.results_path = self.repository / ".basaltwater/agent-model-results.json"
        self.available_path = self.repository / "session-models.json"
        self.available = [
            {"id": "gpt-6-luna", "efforts": ["low", "medium", "high", "xhigh", "max"]},
            {"id": "gpt-6.1-sol", "efforts": ["low", "medium", "high", "xhigh", "max"]},
            {"id": "gpt-6-astra", "efforts": ["low", "medium", "high", "xhigh", "max"]},
        ]
        self._write(self.available_path, self.available)

    def _write(self, path: Path, value: object) -> None:
        path.write_text(json.dumps(value) + "\n", encoding="utf-8")

    def _policy(self) -> dict:
        return json.loads(self.policy_path.read_text(encoding="utf-8"))

    def _recommend(self, task: str = "classification", **kwargs) -> dict:
        return recommend_agent_model(str(self.repository), task, str(self.available_path), **kwargs)

    def _record(self, model: str = "gpt-6-luna", *, task: str = "classification",
                effort: str = "high", outcome: str = "accepted", cost: float | None = None) -> dict:
        return record_model_outcome(str(self.repository), {
            "task": task, "model": model, "effort": effort, "outcome": outcome,
            "cost_usd": cost, "seconds": 20, "rework_minutes": 0, "attempts": 1,
            "validation": "Parent compared all categories with the agreed rules",
        })

    def _minimum(self, task: str, effort: str) -> None:
        policy = self._policy()
        policy["tasks"][task]["effort"] = effort
        self._write(self.policy_path, policy)

    def test_seed_uses_medium_for_bounded_luna_and_low_requires_explicit_policy(self) -> None:
        result = self._recommend()
        self.assertEqual(result["selection"]["model"], "gpt-6-luna")
        self.assertEqual(result["selection"]["effort"], "medium")
        self.assertEqual(result["service"], "standard")
        self.assertTrue(result["provisional"])
        for task in ("documentation", "bounded_test", "app_validation"):
            self.assertEqual(self._recommend(task)["selection"]["model"], "gpt-6-luna")
            self.assertEqual(self._recommend(task)["selection"]["effort"], "medium")
        for task in ("coding", "review"):
            self.assertEqual(self._recommend(task)["selection"]["effort"], "high")
        self._minimum("classification", "none")
        self.assertEqual(self._recommend()["selection"]["effort"], "low")
        self.available[0]["efforts"].insert(0, "none")
        self._write(self.available_path, self.available)
        self.assertEqual(self._recommend()["selection"]["effort"], "none")
        self.assertEqual(self._recommend("coding")["selection"]["model"], "gpt-6.1-sol")

    def test_new_model_is_discovered_then_trialled_before_replacing_incumbent(self) -> None:
        for _ in range(3):
            self._record("gpt-6.1-sol", task="coding", cost=0.5)
        self.available.append({"id": "future-openai-model", "efforts": ["high"]})
        self._write(self.available_path, self.available)
        result = self._recommend("coding")
        self.assertEqual(result["uncatalogued_models"], ["future-openai-model"])
        self.assertTrue(result["refresh_required"])
        policy = self._policy()
        candidate = copy.deepcopy(policy["models"][1])
        candidate.update(id="future-openai-model", input_usd_per_million=1, output_usd_per_million=5)
        policy["models"].append(candidate)
        self._write(self.policy_path, policy)
        result = self._recommend("coding")
        self.assertEqual(result["selection"]["model"], "gpt-6.1-sol")
        self.assertIn("future-openai-model", [item["model"] for item in result["trial_candidates"]])
        for _ in range(3):
            self._record("future-openai-model", task="coding", cost=0.1)
        result = self._recommend("coding")
        self.assertEqual(result["selection"]["model"], "future-openai-model")
        self.assertEqual(result["basis"], "reviewed_cost_per_accepted")
        self.assertFalse(result["provisional"])

    def test_gpt_62_is_provisional_and_keeps_the_proven_older_sol(self) -> None:
        self.available.extend([
            {"id": "gpt-6.2-sol", "efforts": ["high", "max", "ultra"]},
            {"id": "gpt-6.2-astra", "efforts": ["high", "max", "ultra"]},
        ])
        self._write(self.available_path, self.available)
        result = self._recommend("coding")
        self.assertEqual(result["selection"]["model"], "gpt-6.2-sol")
        self.assertTrue(result["provisional"])
        self.assertEqual(result["uncatalogued_models"], [])
        self.assertIsNone(self._recommend("specialist")["selection"])
        selection = self._recommend("specialist", astra_reason="Complex integration")["selection"]
        self.assertEqual((selection["model"], selection["effort"]), ("gpt-6.2-astra", "high"))
        for _ in range(3):
            self._record("gpt-6.1-sol", task="coding", cost=0.5)
        result = self._recommend("coding")
        self.assertEqual(result["selection"]["model"], "gpt-6.1-sol")
        self.assertFalse(result["provisional"])

    def test_current_routes_and_choices_are_scoped_to_supported_settings(self) -> None:
        self.available.extend([
            {"id": "gpt-6.3-astra", "efforts": ["medium", "high", "persistent"]},
            {"id": "gpt-6.2-astra", "efforts": ["medium", "high"]},
            {"id": "gpt-6.1-terra", "efforts": ["low", "medium", "high"]},
            {"id": "gpt-6.2-sol", "efforts": ["low", "medium", "high"]},
        ])
        self._write(self.available_path, self.available)
        for task, model, effort, guidance in (
            ("classification", "gpt-6-luna", "medium", "brief"),
            ("bounded_test", "gpt-6-luna", "medium", "brief"),
            ("regression_design", "gpt-6.2-sol", "medium", "brief"),
            ("visual_review", "gpt-6.1-terra", "medium", "brief"),
            ("implementation", "gpt-6.2-sol", "medium", "brief"),
            ("review", "gpt-6.2-sol", "high", "brief"),
            ("specialist", "gpt-6.3-astra", "high", "brief"),
        ):
            with self.subTest(task=task):
                choice = self._recommend(task, astra_reason="Investigate an integration failure")["selection"]
                self.assertEqual((choice["model"], choice["effort"], choice["guidance"]), (model, effort, guidance))
        self.assertIsNone(self._recommend("specialist")["selection"])
        self._write(self.available_path, [self.available[-2]])
        self.assertIsNone(self._recommend()["selection"])
        self.assertIsNone(self._recommend("coding")["selection"])
        self._write(self.available_path, [{"id": "gpt-6.3-astra", "efforts": ["persistent"]}])
        self.assertIsNone(self._recommend("specialist", astra_reason="Integration failure")["selection"])

    def test_guidance_comparison_is_read_only_and_uses_only_matching_evidence(self) -> None:
        policy = self._policy()
        policy["tasks"]["classification"]["guidance"] = "guided"
        self._write(self.policy_path, policy)
        for _ in range(3):
            self._record(effort="medium")
        paths = (self.policy_path, self.results_path)
        before = [path.read_bytes() for path in paths]
        self.assertFalse(self._recommend()["provisional"])
        parser = argparse.ArgumentParser()
        add_agent_subparser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["agent", "models", "recommend", str(self.repository), "classification",
                                  "--available", str(self.available_path), "--guidance", "brief", "--json"])
        with patch("builtins.print") as output:
            self.assertEqual(run_agent_command(args), 0)
        result = json.loads(output.call_args.args[0])
        self.assertEqual(result["guidance_override"], "brief")
        self.assertTrue(result["provisional"])
        self.assertEqual(result["selection"]["samples"], 0)
        self.assertEqual({row["guidance"] for row in result["trial_candidates"]}, {"brief"})
        self.assertEqual(self._recommend(guidance="guided")["selection"]["samples"], 3)
        self.assertIsNone(self._recommend()["guidance_override"])
        with self.assertRaisesRegex(ValueError, "guidance"):
            self._recommend(guidance="auto")
        self.assertEqual([path.read_bytes() for path in paths], before)

    def test_guidance_override_does_not_pool_outcomes_or_relabel_history(self) -> None:
        # A project initialized with the earlier guided default keeps it.
        policy = self._policy()
        policy["models"][0]["guidance"] = "guided"
        self._write(self.policy_path, policy)
        self._record(effort="medium")
        parser = argparse.ArgumentParser()
        add_agent_subparser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["agent", "models", "record", str(self.repository), "--task", "classification",
                                  "--effort", "medium", "--model", "gpt-6-luna", "--guidance", "brief",
                                  "--outcome", "failed", "--validation", "Missed a required field"])
        with patch("builtins.print"):
            self.assertEqual(run_agent_command(args), 0)
        self.assertEqual(self._recommend()["selection"]["accepted"], 1)
        policy["tasks"]["classification"]["guidance"] = "brief"
        self._write(self.policy_path, policy)
        result = self._recommend()["selection"]
        self.assertEqual((result["guidance"], result["samples"], result["failed"]), ("brief", 1, 1))
        history = json.loads(self.results_path.read_text())
        del history["runs"][0]["guidance"]
        self._write(self.results_path, history)
        self.assertEqual({row["guidance"] for row in report_model_outcomes(str(self.repository))},
                         {"brief", "unspecified"})
        del policy["tasks"]["classification"]["guidance"]
        del policy["models"][0]["guidance"]
        self._write(self.policy_path, policy)
        self.assertEqual(self._recommend()["selection"]["accepted"], 1)

    def test_estimate_uses_full_request_rates_only_above_the_input_threshold(self) -> None:
        policy = self._policy()
        rule = policy["tasks"]["coding"]
        for tokens, band, expected in ((272000, "short", 0.554), (272001, "long", 1.103004)):
            rule["expected_input_tokens"] = tokens
            self._write(self.policy_path, policy)
            choice = self._recommend("coding")["selection"]
            self.assertEqual(choice["price_band"], band)
            self.assertAlmostEqual(choice["estimated_token_cost_usd"], expected)
        del policy["models"][1]["long_context"]
        self._write(self.policy_path, policy)
        self.assertEqual(self._recommend("coding")["selection"]["price_band"], "base_only")

    def test_invalid_guidance_and_long_context_rates_fail_validation(self) -> None:
        for invalid in (None, True, "verbose", ["brief"]):
            for row in ("model", "task"):
                policy = self._policy()
                target = policy["models"][0] if row == "model" else policy["tasks"]["coding"]
                target["guidance"] = invalid
                with self.assertRaisesRegex(ValueError, "guidance"):
                    validate_model_policy(policy)
        for tier in (None, {}, {"above_input_tokens": True}, {"above_input_tokens": 1},
                     {"above_input_tokens": 1, "input_usd_per_million": 1, "output_usd_per_million": -1}):
            policy = self._policy()
            policy["models"][0]["long_context"] = tier
            with self.assertRaises(ValueError):
                validate_model_policy(policy)

    def test_recommendation_explains_a_missed_threshold_using_only_matching_recent_runs(self) -> None:
        for outcome in ("accepted", "accepted", "accepted", "reworked"):
            self._record(effort="medium", outcome=outcome)
        history = json.loads(self.results_path.read_text())
        history["runs"][0]["date"] = "2026-01-01"
        self._write(self.results_path, history)
        result = self._recommend(guidance="brief")
        self.assertEqual(result["selection"]["model"], "gpt-6.1-sol")
        self.assertEqual(result["below_acceptance"], [{
            "model": "gpt-6-luna", "effort": "medium", "guidance": "brief",
            "accepted": 2, "samples": 3, "minimum_acceptance": 0.8,
        }])
        self.assertEqual(self._recommend(guidance="guided")["below_acceptance"], [])
        policy = self._policy()
        policy["minimum_acceptance"] = 2 / 3
        self._write(self.policy_path, policy)
        result = self._recommend()
        self.assertEqual(result["below_acceptance"], [])
        self.assertEqual(result["selection"]["model"], "gpt-6-luna")

    def test_failure_evidence_escalates_and_actual_costs_include_failed_attempts(self) -> None:
        for _ in range(3):
            self._record(effort="medium", outcome="failed", cost=1)
        self.assertEqual(self._recommend()["selection"]["model"], "gpt-6.1-sol")
        for _ in range(17):
            self._record(effort="medium", cost=0.1)
        for _ in range(3):
            self._record("gpt-6.1-sol", cost=0.2)
        result = self._recommend()
        self.assertEqual(result["selection"]["model"], "gpt-6.1-sol")
        self.assertEqual(result["basis"], "reviewed_cost_per_accepted")
        luna = next(row for row in report_model_outcomes(str(self.repository)) if row["model"] == "gpt-6-luna")
        self.assertEqual(luna["failed"], 3)
        self.assertAlmostEqual(luna["cost_per_accepted_usd"], 4.7 / 17)

    def test_unknown_costs_do_not_become_free_and_schemas_do_not_mix(self) -> None:
        for _ in range(3):
            self._record()
            self._record("gpt-6.1-sol", cost=0)
        result = self._recommend()
        self.assertEqual(result["basis"], "token_cost_estimate")
        self.assertEqual(result["selection"]["model"], "gpt-6-luna")
        self.assertIsNone(result["selection"]["cost_per_accepted_usd"])
        policy = self._policy()
        policy["tasks"]["classification"]["evaluation"] = "v2"
        self._write(self.policy_path, policy)
        self.assertEqual(self._recommend()["selection"]["samples"], 0)
        self._record()
        rows = report_model_outcomes(str(self.repository))
        self.assertEqual({row["evaluation"] for row in rows}, {"v1", "v2"})

    def test_proven_higher_effort_remains_eligible_after_default_fails(self) -> None:
        self._minimum("coding", "medium")
        for _ in range(3):
            self._record("gpt-6.1-sol", task="coding", effort="medium", outcome="failed", cost=0.1)
            self._record("gpt-6.1-sol", task="coding", effort="high", cost=0.5)
        result = self._recommend("coding")
        self.assertEqual(result["selection"]["model"], "gpt-6.1-sol")
        self.assertEqual(result["selection"]["effort"], "high")
        self.assertFalse(result["provisional"])
        self.assertEqual(result["basis"], "reviewed_cost_per_accepted")
        # Losing a supported setting must also remove its otherwise proven evidence.
        self._write(self.available_path, [{"id": "gpt-6.1-sol", "efforts": ["medium"]}])
        self.assertIsNone(self._recommend("coding")["selection"])

    def test_efforts_compete_by_cost_and_sparse_higher_effort_needs_a_trial(self) -> None:
        self._minimum("coding", "medium")
        for _ in range(3):
            self._record("gpt-6.1-sol", task="coding", effort="medium", cost=0.5)
            self._record("gpt-6.1-sol", task="coding", effort="high", cost=0.1)
        self.assertEqual(self._recommend("coding")["selection"]["effort"], "high")
        self._record("gpt-6.1-sol", task="coding", effort="medium")
        result = self._recommend("coding")
        self.assertEqual(result["basis"], "token_cost_estimate")
        self.assertEqual(result["selection"]["effort"], "medium")
        policy = self._policy()
        policy["tasks"]["coding"]["evaluation"] = "v2"
        self._write(self.policy_path, policy)
        self._record("gpt-6.1-sol", task="coding", effort="high", cost=0.1)
        result = self._recommend("coding")
        self.assertEqual(result["selection"]["effort"], "medium")
        self.assertIn("high", [item["effort"] for item in result["trial_candidates"]])

    def test_new_lower_effort_does_not_displace_proven_setting(self) -> None:
        self._minimum("classification", "none")
        for _ in range(3):
            self._record()
        self.available[0]["efforts"].insert(0, "none")
        self._write(self.available_path, self.available)
        result = self._recommend()
        self.assertEqual(result["selection"]["effort"], "high")
        self.assertFalse(result["provisional"])
        self.assertIn("none", [item["effort"] for item in result["trial_candidates"]])

    def test_unobserved_rework_stays_unknown_with_known_subtotal(self) -> None:
        self._record()
        record_model_outcome(str(self.repository), {
            "task": "classification", "model": "gpt-6-luna", "effort": "high",
            "outcome": "reworked", "attempts": 1, "validation": "Parent corrected an ambiguous category",
        })
        row = report_model_outcomes(str(self.repository))[0]
        self.assertEqual(row["rework_samples"], 1)
        self.assertEqual(row["known_rework_minutes"], 0)
        self.assertIsNone(row["rework_minutes"])

    def test_omitted_optional_telemetry_is_unknown_and_history_can_be_extended(self) -> None:
        for _ in range(3):
            self._record()
        history = json.loads(self.results_path.read_text(encoding="utf-8"))
        for run in history["runs"]:
            for field in ("cost_usd", "seconds", "rework_minutes"):
                del run[field]
        self._write(self.results_path, history)
        row = report_model_outcomes(str(self.repository))[0]
        self.assertEqual(row["accepted"], 3)
        self.assertEqual(row["cost_samples"], 0)
        self.assertEqual(row["rework_samples"], 0)
        self.assertIsNone(row["cost_per_accepted_usd"])
        self.assertIsNone(row["rework_minutes"])
        self.assertIsNone(row["mean_seconds"])
        self.assertFalse(self._recommend()["provisional"])
        self._record()
        saved = json.loads(self.results_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["runs"][:3], history["runs"])
        self.assertEqual(report_model_outcomes(str(self.repository))[0]["samples"], 4)

    def test_oversized_numeric_values_are_validation_errors_and_preserve_history(self) -> None:
        self._record()
        before = self.results_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "finite number"):
            self._record(cost=10 ** 400)
        self.assertEqual(self.results_path.read_bytes(), before)
        policy = self._policy()
        policy["models"][0]["input_usd_per_million"] = 10 ** 400
        self._write(self.policy_path, policy)
        parser = argparse.ArgumentParser()
        add_agent_subparser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["agent", "models", "report", str(self.repository), "--json"])
        with patch("builtins.print") as output:
            self.assertEqual(run_agent_command(args), 2)
        self.assertIn("finite number", output.call_args.args[0])

    def test_overflowing_statistics_and_estimates_fail_without_invalid_json(self) -> None:
        for _ in range(2):
            self._record(cost=1e308)
        before = self.results_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "total recorded cost"):
            report_model_outcomes(str(self.repository))
        self.assertEqual(self.results_path.read_bytes(), before)
        policy = self._policy()
        policy["tasks"]["classification"]["expected_input_tokens"] = 1e308
        policy["models"][0]["long_context"]["input_usd_per_million"] = 1e308
        self._write(self.policy_path, policy)
        with self.assertRaisesRegex(ValueError, "estimated token cost"):
            self._recommend()

    def test_mixed_numeric_telemetry_validates_totals_and_preserves_finite_means(self) -> None:
        self._record(effort="medium")
        sample = json.loads(self.results_path.read_text())["runs"][0]
        for field in ("cost_usd", "rework_minutes", "seconds"):
            with self.subTest(field=field):
                runs = [dict(sample, **{field: value}) for value in (10**308, 10**308, 1.0)]
                self._write(self.results_path, {"schema_version": 1, "runs": runs})
                if field == "seconds":
                    row = report_model_outcomes(str(self.repository))[0]
                    self.assertEqual(row["mean_seconds"], (2 * 10**308 + 1) / 3)
                else:
                    with self.assertRaisesRegex(ValueError, "total recorded"):
                        self._recommend()

    def test_results_schema_version_requires_an_integer(self) -> None:
        self._record()
        history = json.loads(self.results_path.read_text(encoding="utf-8"))
        for version in (True, 1.0):
            with self.subTest(version=version):
                history["schema_version"] = version
                self._write(self.results_path, history)
                with self.assertRaisesRegex(ValueError, "results schema"):
                    report_model_outcomes(str(self.repository))

    def test_old_evidence_and_stale_catalog_need_fresh_evaluation(self) -> None:
        for _ in range(3):
            self._record("gpt-6.1-sol", cost=0.2)
        results = json.loads(self.results_path.read_text(encoding="utf-8"))
        for run in results["runs"]:
            run["date"] = "2026-01-01"
        self._write(self.results_path, results)
        self.assertEqual(self._recommend()["selection"]["model"], "gpt-6-luna")
        result = self._recommend(today=date(2026, 12, 1))
        self.assertIsNone(result["selection"])
        self.assertTrue(result["refresh_required"])
        self.assertEqual(set(result["stale_models"]), {"gpt-6-luna", "gpt-6.1-sol"})

    def test_astra_needs_a_reason_and_unsafe_runtime_efforts_are_excluded(self) -> None:
        self.assertIsNone(self._recommend("specialist")["selection"])
        self.assertEqual(self._recommend("specialist", astra_reason="Independent specialized analysis")
                         ["selection"]["model"], "gpt-6-astra")
        self._write(self.available_path, [{"id": "gpt-6-luna", "efforts": ["max", "ultra"]}])
        self.assertIsNone(self._recommend()["selection"])
        policy = self._policy()
        policy["models"][0]["efforts"] = ["max"]
        with self.assertRaisesRegex(ValueError, "exclude max"):
            validate_model_policy(policy)

    def test_cache_visibility_and_exact_supported_efforts(self) -> None:
        self._write(self.available_path, {"models": [
            {"slug": "gpt-6-luna", "visibility": "hide", "supported_reasoning_levels": [{"effort": "low"}]},
            {"slug": "gpt-6.1-sol", "visibility": "list", "supported_reasoning_levels": [{"effort": "high"}]},
        ]})
        self.assertEqual(self._recommend()["selection"]["model"], "gpt-6.1-sol")
        self._write(self.available_path, [{"id": "gpt-6-luna", "efforts": []}])
        self.assertIsNone(self._recommend()["selection"])

    def test_t3_capabilities_use_one_runnable_codex_catalog_and_standard_service(self) -> None:
        model = {"id": "gpt-6.2-sol", "options": [
            {"id": "reasoningEffort", "values": ["high", "max", "ultra"]},
            {"id": "serviceTier", "values": ["default", "priority"], "default": "priority"},
        ]}
        codex = {"driverKind": "codex", "canRunChildTask": True, "models": [model]}
        providers = [
            {"driverKind": "claudeAgent", "canRunChildTask": True, "models": [{"id": "claude-opus"}]},
            {"driverKind": "codex", "canRunChildTask": False, "models": []},
            codex,
        ]
        self._write(self.available_path, {"providers": providers})
        result = self._recommend("coding")
        self.assertEqual(result["selection"]["model"], "gpt-6.2-sol")
        self.assertEqual(result["selection"]["effort"], "high")
        self.assertEqual(result["service"], "standard")
        self.assertEqual(result["uncatalogued_models"], [])

        model["options"][1]["values"] = ["priority"]
        self._write(self.available_path, {"providers": providers})
        self.assertIsNone(self._recommend("coding")["selection"])
        model["options"][0]["values"] = [True]
        self._write(self.available_path, {"providers": providers})
        with self.assertRaisesRegex(ValueError, "reasoning or service tier"):
            self._recommend("coding")
        for choices in (providers[:-1], [*providers, codex]):
            self._write(self.available_path, {"providers": choices})
            with self.assertRaisesRegex(ValueError, "one child-capable"):
                self._recommend("coding")

    def test_initialization_invalid_outcomes_and_symlinks_preserve_data(self) -> None:
        before = self.policy_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "already exists"):
            init_model_policy(str(self.repository))
        self.assertEqual(self.policy_path.read_bytes(), before)
        self._record()
        before = self.results_path.read_bytes()
        for cost in (float("nan"), float("inf"), -1):
            with self.subTest(cost=cost), self.assertRaises(ValueError):
                self._record(cost=cost)
            self.assertEqual(self.results_path.read_bytes(), before)
        self.results_path.unlink()
        outside = Path(self.temporary.name) / "outside.json"
        outside.write_bytes(before)
        self.results_path.symlink_to(outside)
        with self.assertRaises(OSError):
            self._record()
        self.assertEqual(outside.read_bytes(), before)

    def test_linked_worktree_routes_to_primary_and_shared_lock_refuses_concurrent_writer(self) -> None:
        import fcntl

        worktree = Path(self.temporary.name) / "worker"
        worktree.mkdir()
        self.assertEqual(recommend_agent_model(str(worktree), "coding", str(self.available_path))
                         ["selection"]["model"], "gpt-6.1-sol")
        with (self.repository / ".git/basaltwater-agent-models.lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, "Another parent"):
                self._record()
        self._record()
        self.assertEqual(len(report_model_outcomes(str(worktree))), 1)

    def test_cli_routes_and_empty_recommendation_returns_nonzero(self) -> None:
        parser = argparse.ArgumentParser()
        add_agent_subparser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["agent", "models", "recommend", str(self.repository), "specialist",
                                  "--available", str(self.available_path), "--json"])
        with patch("builtins.print"):
            self.assertEqual(run_agent_command(args), 1)
        args = parser.parse_args(["agent", "models", "report", str(self.repository), "--json"])
        with patch("builtins.print"):
            self.assertEqual(run_agent_command(args), 0)


if __name__ == "__main__":
    unittest.main()
