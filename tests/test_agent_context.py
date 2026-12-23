"""Context defaults preserve user choices and never touch live provider state."""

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
from common.agent_context_steps import configure_agent_context_defaults
from lib.config import SetupConfig
from plugins.common import extend_agent_steps, get_custom_step_functions
from plugins.wsl import build_wsl_steps


class AgentContextDefaultsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        account = SimpleNamespace(pw_dir=str(self.home), pw_uid=os.getuid(), pw_gid=os.getgid())
        lookup = patch("common.agent_context_steps.pwd.getpwnam", return_value=account)
        lookup.start()
        self.addCleanup(lookup.stop)
        support = patch.object(context, "_opencode_update_major")
        self.support = support.start()
        self.addCleanup(support.stop)
        executable = patch.object(context, "_opencode_executable", return_value=None)
        self.executable = executable.start()
        self.addCleanup(executable.stop)

    def config(self, **kwargs):
        values = dict(host="testhost", username="agent", system_type="agent_vm")
        values.update(kwargs)
        return SetupConfig(**values)

    def write(self, relative, content):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def test_vm_uses_system_codex_defaults_without_creating_personal_config(self):
        configure_agent_context_defaults(self.config(install_codex=True))
        self.assertFalse((self.home / ".codex").exists())

    def test_explicit_local_codex_budget_and_scope_are_preserved_byte_for_byte(self):
        path = self.write(".codex/config.toml", 'model_auto_compact_token_limit = 800000\nmodel_auto_compact_token_limit_scope = "body_after_prefix"\n')
        previous = path.read_bytes()
        configure_agent_context_defaults(self.config(system_type="agent_cachyos", install_codex=True))
        self.assertEqual(path.read_bytes(), previous)

    def test_claude_retains_explicit_global_and_per_model_choices(self):
        value = {"autoCompactWindow": 800_000, "modelSettings": {"claude-haiku-5-5": {"autoCompactWindow": 500_000}},
                 "env": {"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "90"}}
        path = self.write(".claude/settings.json", json.dumps(value))
        previous = path.read_bytes()
        configure_agent_context_defaults(self.config(install_claude=True))
        self.assertEqual(path.read_bytes(), previous)

    def test_existing_claude_context_policy_is_not_changed_by_adding_other_defaults(self):
        for value in (
            {"autoCompactWindow": 800_000},
            {"autoCompactEnabled": False},
            {"autoCompactEnabled": True},
            {"modelSettings": {"claude-sonnet-5-5": {"autoCompactWindow": 800_000}}},
            {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "800000"}},
            {"env": {"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "90"}},
            {"env": {"DISABLE_AUTO_COMPACT": "1"}},
        ):
            with self.subTest(value=value):
                path = self.write(".claude/settings.json", json.dumps(value))
                self.state_path(".claude/settings.json").unlink(missing_ok=True)
                previous = path.read_bytes()
                configure_agent_context_defaults(self.config(install_claude=True))
                self.assertEqual(path.read_bytes(), previous)

    def test_opencode_jsonc_remains_unchanged_with_native_compaction(self):
        path = self.write(".config/opencode/opencode.jsonc", '''{
          // Existing settings may contain JSONC comments and trailing commas.
          "compaction": {"auto": false},
          "provider": {"openai": {"models": {"gpt-6.1-sol": {
            "limit": {"context": 32000, "output": 4000},
            "options": {"reasoningEffort": "low"}
          }}}},
          "mcp": {"personal": {"type": "local", "command": ["my-server"]}},
        }''')
        config = self.config(install_opencode=True)
        previous = path.read_bytes()
        configure_agent_context_defaults(config)
        self.assertEqual(path.read_bytes(), previous)
        from common.browser_automation_steps import _load_opencode_config

        value = _load_opencode_config(str(path))
        self.assertFalse(value["compaction"]["auto"])
        model = value["provider"]["openai"]["models"]["gpt-6.1-sol"]
        self.assertEqual(model["limit"], {"context": 32000, "output": 4000})
        self.assertEqual(model["options"], {"reasoningEffort": "low"})
        self.assertEqual(value["mcp"]["personal"]["command"], ["my-server"])
        self.assertFalse(path.with_suffix(".json").exists())
        previous = path.read_bytes()
        configure_agent_context_defaults(config)
        self.assertEqual(path.read_bytes(), previous)

    def vendor_opencode(self, major=2):
        self.executable.return_value = str(self.home / ".opencode/bin/opencode")
        self.support.return_value = major

    def test_vendor_opencode_2_installs_its_own_updates(self):
        self.vendor_opencode()
        config = self.config(install_opencode=True)
        configure_agent_context_defaults(config)
        path = self.home / ".config/opencode/opencode.json"
        self.assertEqual(json.loads(path.read_text()), {"update": "auto"})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        previous = path.read_bytes()
        with patch.object(context, "write_text_atomic") as write:
            configure_agent_context_defaults(config)
            write.assert_not_called()
        self.assertEqual(path.read_bytes(), previous)

    def test_opencode_update_policy_keeps_jsonc_comments(self):
        self.vendor_opencode()
        original = '{\n  // Personal servers.\n  "mcp": {"personal": {"type": "local", "command": ["x"]}},\n}\n'
        path = self.write(".config/opencode/opencode.jsonc", original)
        configure_agent_context_defaults(self.config(install_opencode=True))
        content = path.read_text()
        self.assertIn("// Personal servers.", content)
        self.assertEqual(content, '{\n  "update": "auto",' + original[1:])
        self.assertFalse(path.with_suffix(".json").exists())

    def test_user_opencode_update_choice_is_preserved(self):
        self.vendor_opencode()
        for name, content in (("opencode.json", '{"update": "notify"}'),
                              ("opencode.jsonc", '{"update": "disable"}'),
                              ("config.json", '{"autoupdate": false}')):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                account = SimpleNamespace(pw_dir=temporary, pw_uid=os.getuid(), pw_gid=os.getgid())
                self.executable.return_value = str(Path(temporary) / ".opencode/bin/opencode")
                path = Path(temporary) / ".config/opencode" / name
                path.parent.mkdir(parents=True)
                path.write_text(content)
                with patch.object(context.pwd, "getpwnam", return_value=account):
                    configure_agent_context_defaults(self.config(install_opencode=True))
                self.assertEqual(path.read_text(), content)
                self.assertEqual(sorted(p.name for p in path.parent.glob("*.json*")), [name])

    def test_opencode_updates_are_left_alone_outside_vendor_opencode_2(self):
        for case in ("external", "legacy", "unqualified", "hardened"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                account = SimpleNamespace(pw_dir=temporary, pw_uid=os.getuid(), pw_gid=os.getgid())
                self.executable.return_value = ("/usr/local/bin/opencode" if case == "external"
                                                else str(Path(temporary) / ".opencode/bin/opencode"))
                self.support.return_value = 1 if case == "legacy" else 2
                plugin = Path(temporary) / ".config/opencode/plugins/basaltwater-context.js"
                if case == "unqualified":
                    plugin.parent.mkdir(parents=True)
                    plugin.write_text("// personal plugin\n")
                    self.support.side_effect = RuntimeError("unqualified")
                with patch.object(context.pwd, "getpwnam", return_value=account):
                    configure_agent_context_defaults(self.config(install_opencode=True,
                                                                 harden_agent=case == "hardened"))
                self.support.side_effect = None
                self.assertEqual(list((Path(temporary) / ".config/opencode").glob("*.json*")), [])

    def test_unreadable_opencode_config_skips_only_the_update_policy(self):
        self.vendor_opencode()
        target = self.write("dotfiles/opencode.json", "{}")
        links = self.home / ".config/opencode/opencode.json"
        links.parent.mkdir(parents=True)
        links.symlink_to(target)
        configure_agent_context_defaults(self.config(install_opencode=True))
        self.assertEqual(target.read_text(), "{}")
        links.unlink()
        broken = self.write(".config/opencode/opencode.jsonc", "{")
        configure_agent_context_defaults(self.config(install_opencode=True))
        self.assertEqual(broken.read_text(), "{")
        self.assertFalse(links.exists())
        self.assertFalse((self.home / ".config/opencode/plugins/basaltwater-context.js").exists())

    def test_hardening_removes_only_an_unchanged_setup_update_policy(self):
        self.vendor_opencode()
        original = '{\n  // Keep this.\n  "share": "manual"\n}\n'
        path = self.write(".config/opencode/opencode.jsonc", original)
        configure_agent_context_defaults(self.config(install_opencode=True))
        self.assertIn('"update": "auto"', path.read_text())
        configure_agent_context_defaults(self.config(install_opencode=True, harden_agent=True))
        self.assertEqual(path.read_text(), original)
        self.assertFalse((path.parent / ".basaltwater-update-state.json").exists())

        configure_agent_context_defaults(self.config(install_opencode=True))
        self.assertIn('"update": "auto"', path.read_text())
        edited = original.replace('"share": "manual"', '"share": "manual",\n  "update": "auto"')
        path.write_text(edited)
        configure_agent_context_defaults(self.config(install_opencode=True, harden_agent=True))
        self.assertEqual(path.read_text(), edited)

    def test_interrupted_opencode_update_policy_is_added_on_retry(self):
        self.vendor_opencode()
        config = self.config(install_opencode=True)
        real_write = context.write_text_atomic

        def interrupted(path, *args, **kwargs):
            if path.endswith("opencode.json"):
                raise OSError("interrupted policy")
            real_write(path, *args, **kwargs)
        with patch.object(context, "write_text_atomic", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted policy"):
                configure_agent_context_defaults(config)
        configure_agent_context_defaults(config)
        path = self.home / ".config/opencode/opencode.json"
        self.assertEqual(json.loads(path.read_text()), {"update": "auto"})
        configure_agent_context_defaults(self.config(install_opencode=True, harden_agent=True))
        self.assertEqual(json.loads(path.read_text()), {})

    def state_path(self, relative):
        path = self.home / relative
        return path.with_name(f".{path.name}.basaltwater-context.json")

    def test_untracked_small_user_budget_is_preserved_during_migration(self):
        path = self.write(".codex/config.toml", 'model_auto_compact_token_limit = 80000\n')
        previous = path.read_bytes()
        configure_agent_context_defaults(self.config(system_type="agent_cachyos", install_codex=True))
        self.assertEqual(path.read_bytes(), previous)

    def test_simultaneous_setup_is_rejected_before_replacing_configuration(self):
        from lib.agent.context_state import context_lock

        config = self.config(install_claude=True)
        path = self.write(".claude/settings.json", "{}")
        configure_agent_context_defaults(config)
        previous = path.read_bytes()
        with context_lock(path.with_name(f".{path.name}.basaltwater-context.lock"), os.getuid(), os.getgid()):
            with self.assertRaisesRegex(RuntimeError, "Another context setup"):
                configure_agent_context_defaults(config)
        self.assertEqual(path.read_bytes(), previous)

    def test_malformed_configs_are_preserved(self):
        for content in ('', '[]', '{broken', '{"env": []}', '{"autoCompactWindow": 100000, "modelSettings": null}', '{"model": "a", "model": "b"}'):
            with self.subTest(content=content):
                path = self.write(".claude/settings.json", content)
                with self.assertRaises(ValueError):
                    configure_agent_context_defaults(self.config(install_claude=True))
                self.assertEqual(path.read_text(), content)

    def test_symlink_fifo_and_hardlink_configs_are_rejected_without_modifying_target(self):
        target = self.write("outside.json", '{"personal": true}')
        path = self.home / ".claude/settings.json"
        path.parent.mkdir()
        for kind in ("symlink", "fifo", "hardlink"):
            with self.subTest(kind=kind):
                if kind == "symlink":
                    path.symlink_to(target)
                elif kind == "fifo":
                    os.mkfifo(path)
                else:
                    os.link(target, path)
                try:
                    with self.assertRaises((OSError, ValueError)):
                        configure_agent_context_defaults(self.config(install_claude=True))
                    self.assertEqual(target.read_text(), '{"personal": true}')
                finally:
                    path.unlink()

    def test_symlinked_ancestor_is_rejected(self):
        directory = self.home / "elsewhere"
        directory.mkdir()
        (self.home / ".claude").symlink_to(directory, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Unsafe agent configuration directory"):
            configure_agent_context_defaults(self.config(install_claude=True))
        self.assertEqual(list(directory.iterdir()), [])

    def test_dry_run_and_unselected_tools_do_not_read_or_write(self):
        for config in (self.config(install_claude=True, dry_run=True), self.config()):
            with patch("common.agent_context_steps.pwd.getpwnam") as lookup:
                configure_agent_context_defaults(config)
                lookup.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_context_step_is_exported_and_follows_payload_before_t3(self):
        self.assertIs(get_custom_step_functions()["configure_agent_context_defaults"], configure_agent_context_defaults)
        config = self.config(install_codex=True, install_claude=True, agent_payload=True, web_interfaces=["t3code"])
        steps = []
        extend_agent_steps(config, steps)
        labels = [label for label, _ in steps]
        self.assertLess(labels.index("Copying agent tool configuration"), labels.index("Configuring agent context budgets"))
        self.assertLess(labels.index("Configuring agent context budgets"), labels.index("Installing T3 Code web interface"))

    def test_wsl_plan_configures_user_context_defaults(self):
        config = self.config(system_type="server_wsl", machine_type="wsl", install_codex=True)
        functions = [function for _, function in build_wsl_steps(config)]
        self.assertIn(configure_agent_context_defaults, functions)


if __name__ == "__main__":
    unittest.main()
