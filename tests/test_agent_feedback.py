"""Regression tests for agent-session workflow feedback."""

from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from lib.agent import cli as agent_cli
from lib.agent.readiness import load_agent_readiness_record


class AgentCapabilityFeedbackTests(unittest.TestCase):
    def _parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="command")
        agent_cli.add_agent_subparser(subparsers)
        return parser

    def test_default_inventory_and_manual_record_allow_absent_clients(self) -> None:
        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(os.environ, {"HOME": home}),
            patch.object(agent_cli, "_tool_path", side_effect=lambda tool, _: "/example/codex" if tool == "codex" else None),
            patch.object(agent_cli, "_tool_version", return_value="codex-cli 1.0"),
            patch.object(agent_cli, "inspect_host_readiness", return_value={"capability": "host", "healthy": True}),
            patch.object(agent_cli, "_t3_readiness_expected", return_value=False),
        ):
            for options in ([], ["--record"]):
                args = self._parser().parse_args(["agent", "doctor", "--json", *options])
                with self.subTest(options=options), redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(agent_cli.run_agent_command(args), 0)
                    payload = json.loads(output.getvalue())
                    self.assertTrue(payload["ok"])
                    required = {item["tool"]: item["required"] for item in payload["tools"]}
                    self.assertEqual(required, {"gh": False, "codex": True, "claude": False, "opencode": False})
            record = load_agent_readiness_record(home=home)
            self.assertTrue(record["healthy"])
            self.assertEqual({item["tool"]: item["required"] for item in record["tools"]}, required)
            self.assertEqual(agent_cli._readiness_failure_details(record), [])
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(agent_cli.run_agent_command(self._parser().parse_args(["agent", "doctor"])), 0)
            self.assertIn("claude: not installed (optional inventory)", output.getvalue())

    def test_missing_explicit_client_and_failed_installed_client_are_unhealthy(self) -> None:
        for options, expected in ((["--tool", "claude"], "claude"), ([], "opencode")):
            with (
                self.subTest(options=options),
                tempfile.TemporaryDirectory() as home,
                patch.dict(os.environ, {"HOME": home}),
                patch.object(agent_cli, "_tool_path", side_effect=lambda tool, _: "/example/opencode" if tool == "opencode" else None),
                patch.object(agent_cli, "_tool_version", return_value=None),
                redirect_stdout(io.StringIO()) as output,
            ):
                args = self._parser().parse_args(["agent", "doctor", "--json", *options])
                self.assertEqual(agent_cli.run_agent_command(args), 1)
                result = json.loads(output.getvalue())
                self.assertEqual(result["issue"], "readiness_failed")
                self.assertEqual([item["tool"] for item in result["tools"] if item["required"]], [expected])
                self.assertFalse(agent_cli._selected_tools_readiness_healthy(result, [expected]))
                self.assertEqual(len(agent_cli._readiness_failure_details(result)), 1)

    def test_all_capabilities_includes_supported_tools_and_each_capability(self) -> None:
        args = self._parser().parse_args(
            ["agent", "doctor", "--all-capabilities", "--json"]
        )
        output = io.StringIO()
        capability_results = {
            "browser": {"capability": "browser", "healthy": True},
            "development": {"capability": "development", "healthy": True},
            "host": {"capability": "host", "healthy": True},
            "t3code": {"capability": "t3code", "healthy": True},
        }

        with (
            patch.object(
                agent_cli,
                "inspect_agent_tools",
                return_value=[
                    {"tool": "codex", "installed": True},
                    {"tool": "claude", "installed": False},
                    {"tool": "antigravity", "installed": False, "healthy": False},
                ],
            ) as inspect_tools,
            patch.object(
                agent_cli,
                "inspect_browser_automation",
                return_value=capability_results["browser"],
            ),
            patch.object(
                agent_cli,
                "inspect_development_readiness",
                return_value=capability_results["development"],
            ),
            patch.object(
                agent_cli,
                "inspect_host_readiness",
                return_value=capability_results["host"],
            ),
            patch.object(
                agent_cli,
                "inspect_t3code",
                return_value=capability_results["t3code"],
            ),
            redirect_stdout(output),
        ):
            result = agent_cli.run_agent_command(args)

        self.assertEqual(result, 0)
        inspect_tools.assert_called_once_with(list(agent_cli.AGENT_DOCTOR_TOOLS))
        payload = json.loads(output.getvalue())
        tools = payload["tools"]
        self.assertEqual(
            [(entry["tool"], entry["required"]) for entry in tools],
            [("codex", True), ("claude", False), ("antigravity", False)],
        )
        self.assertEqual(
            [entry["capability"] for entry in payload["capabilities"]],
            list(agent_cli.AGENT_DOCTOR_CAPABILITIES),
        )

    def test_all_capabilities_keeps_explicit_missing_tools_required(self) -> None:
        args = self._parser().parse_args(
            [
                "agent",
                "doctor",
                "--tool",
                "claude",
                "--all-capabilities",
                "--json",
            ]
        )
        output = io.StringIO()
        capability_results = {
            "browser": {"capability": "browser", "healthy": True},
            "development": {"capability": "development", "healthy": True},
            "host": {"capability": "host", "healthy": True},
            "t3code": {"capability": "t3code", "healthy": True},
        }

        with (
            patch.object(
                agent_cli,
                "inspect_agent_tools",
                return_value=[{"tool": "claude", "installed": False}],
            ),
            patch.object(
                agent_cli,
                "inspect_browser_automation",
                return_value=capability_results["browser"],
            ),
            patch.object(
                agent_cli,
                "inspect_development_readiness",
                return_value=capability_results["development"],
            ),
            patch.object(
                agent_cli,
                "inspect_host_readiness",
                return_value=capability_results["host"],
            ),
            patch.object(
                agent_cli,
                "inspect_t3code",
                return_value=capability_results["t3code"],
            ),
            redirect_stdout(output),
        ):
            result = agent_cli.run_agent_command(args)

        self.assertEqual(result, 1)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["tools"][0]["required"])
        self.assertEqual(payload["issue"], "readiness_failed")

    def test_all_capabilities_forwards_one_remote_flag(self) -> None:
        args = self._parser().parse_args(
            [
                "agent",
                "doctor",
                "example.test",
                "agent",
                "--all-capabilities",
                "--json",
            ]
        )

        with patch.object(
            agent_cli,
            "_run_remote_agent_lifecycle",
            return_value=0,
        ) as run_remote:
            result = agent_cli.run_agent_command(args)

        self.assertEqual(result, 0)
        self.assertEqual(
            run_remote.call_args.args[2],
            ["--all-capabilities", "--json"],
        )


if __name__ == "__main__":
    unittest.main()
