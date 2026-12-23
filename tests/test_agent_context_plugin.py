"""Migration of owned context limits to native client compaction."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import tomllib
import unittest
from unittest.mock import patch

from common import agent_context_steps as context
from common.agent_security_steps import _codex_config_content
from lib.agent.context_state import context_digest, context_paths, context_projection
from lib.config import SetupConfig


class NativeCompactionMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.account = SimpleNamespace(pw_dir=str(self.home), pw_uid=os.getuid(), pw_gid=os.getgid())
        lookup = patch.object(context.pwd, "getpwnam", return_value=self.account)
        lookup.start()
        self.addCleanup(lookup.stop)

    def config(self, **kwargs):
        return SetupConfig(host="testhost", username="agent", system_type="agent_cachyos", **kwargs)

    def owned_config(self, tool, value, content):
        path = self.home / (".codex/config.toml" if tool == "codex" else ".claude/settings.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        projection = context_projection(value, tool)
        state = {"version": 1, "tool": tool, "overridden": False,
                 "active": {"digest": context_digest(projection), "paths": context_paths(projection)}, "pending": None}
        state_path = path.with_name(f".{path.name}.basaltwater-context.json")
        state_path.write_text(json.dumps(state))
        return path, state_path

    def test_system_codex_config_uses_native_threshold_in_both_postures(self):
        for hardened in (False, True):
            value = tomllib.loads(_codex_config_content(hardened=hardened))
            self.assertNotIn("model_auto_compact_token_limit", value)
            self.assertNotIn("model_auto_compact_token_limit_scope", value)
            self.assertNotIn("model_context_window", value)

    def test_new_install_does_not_create_context_overrides(self):
        with patch.object(context, "_opencode_executable", return_value=None):
            context.configure_agent_context_defaults(self.config(install_codex=True, install_claude=True, install_opencode=True))
        self.assertFalse((self.home / ".codex/config.toml").exists())
        self.assertFalse((self.home / ".claude/settings.json").exists())
        self.assertFalse((self.home / ".config/opencode/plugins/basaltwater-context.js").exists())

    def test_retire_codex_block_preserves_personal_tables_and_is_idempotent(self):
        value = {"model_auto_compact_token_limit": 240000, "model_auto_compact_token_limit_scope": "total"}
        personal = '# personal\nmodel = "example"\n[mcp_servers.mine]\ncommand = "mine"\n'
        path, _ = self.owned_config("codex", value, context._codex_block(value) + personal)
        for _ in range(2):
            context.configure_agent_context_defaults(self.config(install_codex=True))
            self.assertEqual(path.read_text(), personal)

    def test_codex_edited_block_is_preserved(self):
        value = {"model_auto_compact_token_limit": 240000}
        altered = context._codex_block(value).replace("# End Basaltwater", "# personal comment\n# End Basaltwater")
        path, state = self.owned_config("codex", value, altered)
        context.configure_agent_context_defaults(self.config(install_codex=True))
        self.assertEqual(path.read_text(), altered)
        self.assertTrue(json.loads(state.read_text())["overridden"])

    def test_retire_claude_limits_preserves_unrelated_settings(self):
        value = {"autoCompactWindow": 100000, "modelSettings": {"claude-opus-5-6": {"autoCompactWindow": 200000, "effortLevel": "high"}},
                 "env": {"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "80", "EXISTING": "yes"}, "model": "opus"}
        path, _ = self.owned_config("claude", value, json.dumps(value))
        context.configure_agent_context_defaults(self.config(install_claude=True))
        self.assertEqual(json.loads(path.read_text()), {"modelSettings": {"claude-opus-5-6": {"effortLevel": "high"}},
                                                       "env": {"EXISTING": "yes"}, "model": "opus"})
        before = path.read_bytes()
        context.configure_agent_context_defaults(self.config(install_claude=True))
        self.assertEqual(path.read_bytes(), before)

    def test_changed_or_untracked_context_limits_are_preserved(self):
        value = {"autoCompactWindow": 100000}
        path, state_path = self.owned_config("claude", value, json.dumps({"autoCompactWindow": 800000}))
        before = path.read_bytes()
        context.configure_agent_context_defaults(self.config(install_claude=True))
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(json.loads(state_path.read_text())["overridden"])
        state_path.unlink()
        context.configure_agent_context_defaults(self.config(install_claude=True))
        self.assertEqual(path.read_bytes(), before)

    def test_interrupted_claude_retirement_recovers_before_and_after_write(self):
        for after in (False, True):
            with self.subTest(after=after), tempfile.TemporaryDirectory() as temporary:
                self.home = Path(temporary)
                self.account.pw_dir = temporary
                path, state = self.owned_config("claude", {"autoCompactWindow": 100000}, '{"autoCompactWindow":100000,"model":"opus"}')
                write = context.write_text_atomic
                def interrupted(*args, **kwargs):
                    if after:
                        write(*args, **kwargs)
                    raise OSError("interrupted")
                with patch.object(context, "write_text_atomic", side_effect=interrupted):
                    with self.assertRaisesRegex(OSError, "interrupted"):
                        context.configure_agent_context_defaults(self.config(install_claude=True))
                context.configure_agent_context_defaults(self.config(install_claude=True))
                self.assertEqual(json.loads(path.read_text()), {"model": "opus"})
                self.assertIsNone(json.loads(state.read_text())["pending"])

    def test_opencode_retires_owned_or_pending_hook_and_preserves_other_plugins(self):
        for ownership in ("active", "pending", "edited", "untracked", "disabled"):
            with self.subTest(ownership=ownership), tempfile.TemporaryDirectory() as temporary:
                account = SimpleNamespace(pw_dir=temporary, pw_uid=os.getuid(), pw_gid=os.getgid())
                directory = Path(temporary) / ".config/opencode/plugins"
                directory.mkdir(parents=True)
                path = directory / "basaltwater-context.js"
                path.write_text("// old managed plugin\n")
                digest = context_digest({"plugin": path.read_text()})
                state = {"version": 1, "disabled": ownership == "disabled", "active": None, "pending": None}
                state["pending" if ownership == "pending" else "active"] = digest
                if ownership == "edited":
                    path.write_text("// personal edit\n")
                if ownership != "untracked":
                    (directory / ".basaltwater-context-state.json").write_text(json.dumps(state))
                context._retire_opencode_context(account)
                context._retire_opencode_context(account)
                if ownership in ("active", "pending"):
                    self.assertFalse(path.exists())
                else:
                    self.assertTrue(path.exists())

    def test_corrupt_opencode_journal_fails_without_removing_plugin(self):
        directory = self.home / ".config/opencode/plugins"
        directory.mkdir(parents=True)
        path = directory / "basaltwater-context.js"
        path.write_text("// plugin\n")
        (directory / ".basaltwater-context-state.json").write_text('{"version":true}')
        with self.assertRaisesRegex(ValueError, "ownership"):
            context._retire_opencode_context(self.account)
        self.assertTrue(path.exists())

    def test_hostile_claude_journal_does_not_remove_other_settings(self):
        value = {"autoCompactWindow": 100000, "env": {"API_KEY": "private"}}
        path, state_path = self.owned_config("claude", value, json.dumps(value))
        state = json.loads(state_path.read_text())
        state["active"]["paths"] = [["env", "API_KEY"]]
        state_path.write_text(json.dumps(state))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            context.configure_agent_context_defaults(self.config(install_claude=True))
        self.assertEqual(path.read_bytes(), before)

    def test_update_version_probe_accepts_only_supported_versions(self):
        config = self.config(install_opencode=True)
        for version, major in (("1.19.0", 1), ("1.18.9", None), ("2.5.1", 2), ("2.0.0", None), ("3.0.0", None)):
            with self.subTest(version=version), patch.object(context, "_opencode_executable", return_value="/usr/bin/opencode"), \
                    patch.object(context, "run", return_value=SimpleNamespace(stdout=version, returncode=0)):
                if major is None:
                    with self.assertRaisesRegex(RuntimeError, "qualified OpenCode"):
                        context._opencode_update_major(config, self.account)
                else:
                    self.assertEqual(context._opencode_update_major(config, self.account), major)

    def test_update_probe_runs_as_provider_owner(self):
        account = SimpleNamespace(pw_dir="/home/agent", pw_uid=1234)
        with patch.object(context.os, "geteuid", return_value=0), \
                patch.object(context, "_opencode_executable", return_value="/home/agent/.opencode/bin/opencode"), \
                patch.object(context, "run", return_value=SimpleNamespace(stdout="2.5.1", returncode=0)) as run:
            context._opencode_update_major(self.config(install_opencode=True), account)
        self.assertEqual(run.call_args.args[0][:6], ["runuser", "-u", "agent", "--", "env", "-i"])


if __name__ == "__main__":
    unittest.main()
