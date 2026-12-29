"""Tests for agent VM repository/config payload preparation."""

from __future__ import annotations

from contextlib import redirect_stdout
import json
import io
import os
from pathlib import Path
import shlex
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from lib.config import SetupConfig
from lib.setup_common import prepare_agent_payload
from lib.arg_parser import create_setup_argument_parser
from lib.cache import merge_setup_configs
from lib.display import print_setup_summary
from lib.agent.task_api import task_capabilities
from lib.agent.tasks import validate_task


class TestExperimentalClaudeTaskGate(unittest.TestCase):
    def config(self, *flags, remote=False):
        parser = create_setup_argument_parser("test", for_remote=remote)
        arguments = parser.parse_args(list(flags) if remote else ["example.test", "agent", *flags])
        if remote:
            arguments.host = "localhost"
        return SetupConfig.from_args(arguments, "agent_vm")

    def test_gate_round_trips_without_enabling_an_executor(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as home:
                flags = ["--claude"] + (["--experimental-claude-tasks"] if enabled else [])
                config = self.config(*flags)
                saved = config.to_dict()
                self.assertIs(saved["experimental_claude_tasks"], enabled)
                restored = SetupConfig.from_dict(config.host, config.system_type, saved)
                remote = self.config(*shlex.split(" ".join(restored.to_remote_args())), remote=True)
                replay = self.config(*shlex.split(" ".join(restored.to_setup_command()))[5:])
                self.assertEqual(remote.experimental_claude_tasks is True, enabled)
                self.assertEqual(replay.experimental_claude_tasks is True, enabled)
                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    print_setup_summary(restored)
                self.assertEqual("Warning: Experimental Claude" in output.getvalue(), enabled)
                if enabled:
                    for text in ("highly experimental", "basic code tests only", "API rates", "Codex-only"):
                        self.assertIn(text, output.getvalue())
                manager = SimpleNamespace(home=home, available=lambda: False)
                self.assertEqual(task_capabilities(manager)["executors"], ["codex"])
                with self.assertRaisesRegex(ValueError, "supports Codex"):
                    validate_task(dict(title="test", prompt="test", directory=home,
                                       mode="inspect", executor="claude"), home)

    def test_patch_preserves_or_explicitly_revokes_opt_in(self):
        current = self.config("--claude", "--experimental-claude-tasks")
        self.assertTrue(merge_setup_configs(current, self.config()).experimental_claude_tasks)
        revoked = merge_setup_configs(current, self.config("--no-experimental-claude-tasks"))
        self.assertFalse(revoked.experimental_claude_tasks)
        self.assertFalse(revoked.to_dict()["experimental_claude_tasks"])
        self.assertNotIn("--experimental-claude-tasks", revoked.to_remote_args())

    def test_saved_gate_rejects_non_boolean_values(self):
        for value in ("true", "false", 1, [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "must be a boolean"):
                SetupConfig.from_dict("example.test", "agent_vm", {
                    "username": "agent", "agent_tools": ["claude"], "experimental_claude_tasks": value,
                })


class TestAgentPayloadPreparation(unittest.TestCase):
    def test_claude_active_config_skips_account_overrides_without_disclosing_them(self):
        config = SetupConfig(
            host="agent.example", username="agent", system_type="agent_code_vm",
            agent_tools=["claude"], copy_agent_config=True, git_identity_source="none",
        )
        for override in (
            {"env": {"ANTHROPIC_API_KEY": "private-fixture"}},
            {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "private-fixture"}},
            {"env": {"ANTHROPIC_BASE_URL": "private-fixture"}},
            {"env": {"AWS_SECRET_ACCESS_KEY": "private-fixture"}},
            {"env": {"AWS_BEARER_TOKEN_BEDROCK": "private-fixture"}},
            {"env": {"OTEL_EXPORTER_OTLP_HEADERS": "private-fixture"}},
            {"inferenceIdpOidc": {"issuer": "private-fixture"}},
            {"apiKeyHelper": "private-fixture"},
            {"forceLoginOrgUUID": "private-fixture"},
        ):
            with (
                self.subTest(override=list(override.get("env", override))),
                tempfile.TemporaryDirectory() as home,
                tempfile.TemporaryDirectory() as payload,
                patch("lib.setup_common._local_user_home", return_value=home),
                patch("sys.stdout", new_callable=io.StringIO) as output,
            ):
                source = Path(home) / ".claude"
                source.mkdir()
                (source / "settings.json").write_text(json.dumps(override))
                (source / "CLAUDE.md").write_text("Project guidance")
                (source / ".credentials.json").write_text("private-fixture")
                prepare_agent_payload(config, payload)
                target = Path(payload) / "config/claude"
                self.assertEqual(list(target.iterdir()), [target / "CLAUDE.md"])
                self.assertFalse((Path(payload) / "secrets").exists())
                self.assertIn("Skipping Claude settings.json", output.getvalue())
                self.assertNotIn("private-fixture", output.getvalue())
                self.assertEqual(json.loads((source / "settings.json").read_text()), override)

    def test_claude_active_settings_require_unambiguous_regular_json(self):
        config = SetupConfig(
            host="agent.example", username="agent", system_type="agent_vm",
            agent_tools=["claude"], copy_agent_config=True, git_identity_source="none",
        )
        with (
            tempfile.TemporaryDirectory() as home,
            tempfile.TemporaryDirectory() as payload,
            patch("lib.setup_common._local_user_home", return_value=home),
        ):
            settings = Path(home) / ".claude/settings.json"
            settings.parent.mkdir()
            target = Path(payload) / "config/claude/settings.json"
            settings.symlink_to(Path(home) / "other")
            with self.assertRaisesRegex(ValueError, "symlinked source"):
                prepare_agent_payload(config, payload)
            settings.unlink()
            for invalid in ('{"env": {}, "env": {}}', '{"env": []}', '[]'):
                settings.write_text(invalid)
                with self.assertRaises(ValueError):
                    prepare_agent_payload(config, payload)
                self.assertFalse(target.exists())
            settings.write_text('{"model":"sonnet","env":{"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE":"80"}}')
            prepare_agent_payload(config, payload)
            self.assertEqual(target.read_bytes(), settings.read_bytes())
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_opencode_stages_settings_and_personal_plugins_without_runtime_state(self):
        config = SetupConfig(
            host="agent.example", username="agent", system_type="agent_vm",
            agent_tools=["opencode"], copy_agent_config=True, git_identity_source="none",
        )
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as payload, \
                patch.dict(os.environ, {"HOME": home, "SUDO_USER": ""}):
            source = Path(home, ".config/opencode")
            plugins = source / "plugins"
            plugins.mkdir(parents=True)
            settings = source / "opencode.jsonc"
            settings.write_text('{// preferred model\n"model":"opencode/example",}')
            (source / "cli.json").write_text('{}')
            (plugins / "personal.js").write_text("// personal")
            for name in ("node_modules", "plugins/node_modules"):
                directory = source / name
                directory.mkdir()
                (directory / "generated-link").symlink_to("unused")
            for name in ("auth.json", ".env", ".npmrc", "package-lock.json", "plugins/.env.local",
                         "plugins/basaltwater-context.js", "plugins/.basaltwater-context-state.json"):
                (source / name).write_text("private-fixture")
            prepare_agent_payload(config, payload)
            target = Path(payload, "config/opencode")
            self.assertEqual((target / settings.name).read_bytes(), settings.read_bytes())
            self.assertEqual({str(path.relative_to(target)) for path in target.rglob("*")}, {
                "opencode.jsonc", "cli.json", "plugins", "plugins/personal.js",
            })

    def test_opencode_does_not_shadow_refreshed_bundles_with_controller_copies(self):
        config = SetupConfig(host="agent.example", username="agent", system_type="agent_vm",
                             agent_tools=["opencode"], copy_agent_config=True, git_identity_source="none")
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as payload, \
                patch.dict(os.environ, {"HOME": home, "SUDO_USER": ""}):
            skills = Path(home, ".config/opencode/skills")
            old = skills / "nested/basaltwater-t3code"
            old.mkdir(parents=True)
            marker = "---\nname: basaltwater-t3code\nmetadata:\n  managed-by: basaltwater\n---\nstale"
            (old / "SKILL.md").write_text(marker)
            (old / "stale.md").write_text("stale")
            (skills / "basaltwater-t3code.md").write_text(marker)
            personal = skills / "personal"
            personal.mkdir()
            (personal / "SKILL.md").write_text("Personal notes\nmanaged-by: basaltwater")
            prepare_agent_payload(config, payload)
            target = Path(payload, "config/opencode/skills")
            self.assertEqual([p.relative_to(target).as_posix() for p in target.rglob("*.md")], ["personal/SKILL.md"])
            self.assertTrue((old / "SKILL.md").exists())

    def test_opencode_config_skips_credential_overrides_without_disclosing_values(self):
        config = SetupConfig(
            host="agent.example", username="agent", system_type="agent_vm",
            agent_tools=["opencode"], copy_agent_config=True, git_identity_source="none",
        )
        for filename, content in (
            ("opencode.jsonc", '{// test\n"provider":{"opencode-go":{"options":{"apiKey":"private-fixture",}}}}'),
            ("opencode.json", '{"mcp":{"example":{"environment":{"OPENCODE_API_KEY":"private-fixture"}}}}'),
            ("config.json", '{"provider":{"opencode":{"options":{"baseURL":"private-fixture"}}}}'),
            ("config.json", '{"provider":{"example":{"api":"private-fixture"}}}'),
            ("opencode.json", '{"providers":{"example":{"settings":{"tls":{"key":"private-fixture"}}}}}'),
            ("opencode.json", '{"providers":{"example":{"identities":[{"command":["private-fixture"]}]}}}'),
            ("opencode.jsonc", '{"plugins":[["example",{"passphrase":"private-fixture"}]]}'),
        ):
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as home, \
                    tempfile.TemporaryDirectory() as payload, patch.dict(os.environ, {"HOME": home, "SUDO_USER": ""}):
                source = Path(home, ".config/opencode")
                source.mkdir(parents=True)
                (source / filename).write_text(content)
                with redirect_stdout(io.StringIO()) as output:
                    prepare_agent_payload(config, payload)
                self.assertIn("Skipping OpenCode", output.getvalue())
                self.assertNotIn("private-fixture", output.getvalue())
                self.assertFalse(Path(payload, "config/opencode", filename).exists())

    def test_setup_transport_excludes_controller_provider_overrides(self):
        from lib import setup_common

        config = SetupConfig(
            host="agent.example", username="agent", system_type="agent_vm",
            agent_tools=["claude"], git_identity_source="none",
        )
        overrides = {"ANTHROPIC_API_KEY": "private-fixture", "CLAUDE_CONFIG_DIR": "/private/fixture",
                     "OPENCODE_API_KEY": "private-fixture", "OPENCODE_AUTH_CONTENT": "private-fixture",
                     "OPENCODE_CONFIG_CONTENT": "private-fixture", "OPENCODE_SERVER_PASSWORD": "private-fixture",
                     "OPENCODE_PASSWORD": "private-fixture"}
        with (
            tempfile.TemporaryDirectory() as workspace,
            patch.dict(os.environ, {"BASALTWATER_WORKSPACE": workspace, **overrides}),
            patch.object(setup_common, "copy_project_files"),
            patch.object(setup_common, "ensure_remote_sudo", return_value=True),
            patch.object(setup_common, "build_ssh_command", return_value=["ssh"]),
            patch("lib.setup_releases.stage_release_pages"),
            patch.object(setup_common, "run_streamed", return_value=0) as stream,
        ):
            self.assertEqual(setup_common.run_remote_setup(config), 0)
            self.assertTrue(overrides.keys().isdisjoint(stream.call_args.kwargs["env"]))
            self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "private-fixture")

    def test_github_credentials_stage_only_global_git_identity(self):
        with (
            tempfile.TemporaryDirectory() as home,
            tempfile.TemporaryDirectory() as payload_dir,
        ):
            gh_config_dir = os.path.join(home, '.config', 'gh')
            os.makedirs(gh_config_dir)
            with open(
                os.path.join(gh_config_dir, 'hosts.yml'),
                'w',
                encoding='utf-8',
            ) as file_obj:
                file_obj.write('github.com:\n  oauth_token: secret\n')
            os.chmod(os.path.join(gh_config_dir, 'hosts.yml'), 0o600)
            config = SetupConfig(
                host='10.0.0.10',
                username='agentuser',
                system_type='server_dev',
                install_gh=True,
                git_access='read-write',
                git_auth_file=os.path.join(gh_config_dir, 'hosts.yml'),
                copy_agent_keys=True,
            )
            responses = [
                type(
                    'Completed',
                    (),
                    {'returncode': 0, 'stdout': 'Octo Cat\n', 'stderr': ''},
                )(),
                type(
                    'Completed',
                    (),
                    {
                        'returncode': 0,
                        'stdout': 'octo@example.test\n',
                        'stderr': '',
                    },
                )(),
            ]

            with (
                patch.dict(os.environ, {'HOME': home, 'SUDO_USER': ''}),
                patch('lib.setup_common.shutil.which', return_value='/usr/bin/git'),
                patch(
                    'lib.setup_common.subprocess.run',
                    side_effect=responses,
                ) as run_command,
            ):
                prepare_agent_payload(config, payload_dir)

            identity_path = os.path.join(
                payload_dir,
                'config',
                'git',
                'identity.json',
            )
            with open(identity_path, encoding='utf-8') as file_obj:
                self.assertEqual(
                    json.load(file_obj),
                    {'name': 'Octo Cat', 'email': 'octo@example.test'},
                )
            self.assertTrue(config.github_auth_payload)
            self.assertTrue(config.git_identity_payload)
            self.assertEqual(os.stat(identity_path).st_mode & 0o777, 0o600)
            self.assertEqual(
                [call.args[0] for call in run_command.call_args_list],
                [
                    ['/usr/bin/git', 'config', '--global', '--get', 'user.name'],
                    ['/usr/bin/git', 'config', '--global', '--get', 'user.email'],
                ],
            )

    def test_stages_selected_config_and_credentials(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as payload_dir:
            opencode_skill_dir = os.path.join(home, '.config', 'opencode', 'skills', 'review')
            os.makedirs(opencode_skill_dir)
            with open(os.path.join(opencode_skill_dir, 'SKILL.md'), 'w', encoding='utf-8') as file_obj:
                file_obj.write('---\nname: review\ndescription: Review code\n---\n')

            opencode_auth_dir = os.path.join(home, '.local', 'share', 'opencode')
            os.makedirs(opencode_auth_dir)
            with open(os.path.join(opencode_auth_dir, 'auth.json'), 'w', encoding='utf-8') as file_obj:
                file_obj.write('{"token":"secret"}\n')
            os.chmod(os.path.join(opencode_auth_dir, 'auth.json'), 0o600)

            codex_dir = os.path.join(home, '.codex')
            os.makedirs(os.path.join(codex_dir, 'skills', 'review'))
            with open(os.path.join(codex_dir, 'config.toml'), 'w', encoding='utf-8') as file_obj:
                file_obj.write('model = "test"\n')
            with open(os.path.join(codex_dir, 'auth.json'), 'w', encoding='utf-8') as file_obj:
                file_obj.write('{"token":"secret"}\n')
            os.chmod(os.path.join(codex_dir, 'auth.json'), 0o600)

            claude_dir = os.path.join(home, '.claude')
            os.makedirs(os.path.join(claude_dir, 'commands'))
            with open(os.path.join(claude_dir, 'settings.json'), 'w', encoding='utf-8') as file_obj:
                file_obj.write('{}\n')
            with open(os.path.join(claude_dir, '.credentials.json'), 'w', encoding='utf-8') as file_obj:
                file_obj.write('{"token":"secret"}\n')
            os.chmod(os.path.join(claude_dir, '.credentials.json'), 0o600)

            gh_config_dir = os.path.join(home, '.config', 'gh')
            os.makedirs(gh_config_dir)
            with open(os.path.join(gh_config_dir, 'config.yml'), 'w', encoding='utf-8') as file_obj:
                file_obj.write('editor: nvim\n')
            with open(os.path.join(gh_config_dir, 'hosts.yml'), 'w', encoding='utf-8') as file_obj:
                file_obj.write('github.com:\n  oauth_token: secret\n')
            os.chmod(os.path.join(gh_config_dir, 'hosts.yml'), 0o600)

            config = SetupConfig(
                host='10.0.0.10',
                username='agentuser',
                system_type='server_dev',
                install_gh=True,
                install_codex=True,
                install_claude=True,
                install_opencode=True,
                git_auth_file=os.path.join(gh_config_dir, 'hosts.yml'),
                agent_auth_files=[
                    ['codex', os.path.join(codex_dir, 'auth.json')],
                    ['claude', os.path.join(claude_dir, '.credentials.json')],
                    ['opencode', os.path.join(opencode_auth_dir, 'auth.json')],
                ],
                copy_agent_config=True,
                copy_agent_keys=True,
            )

            with patch.dict(os.environ, {'HOME': home, 'SUDO_USER': ''}):
                prepare_agent_payload(config, payload_dir)

            self.assertTrue(os.path.exists(
                os.path.join(payload_dir, 'config', 'opencode', 'skills', 'review', 'SKILL.md')
            ))
            self.assertTrue(os.path.exists(
                os.path.join(payload_dir, 'config', 'codex', 'config.toml')
            ))
            self.assertFalse(os.path.exists(
                os.path.join(payload_dir, 'config', 'codex', 'auth.json')
            ))
            self.assertTrue(os.path.exists(
                os.path.join(payload_dir, 'secrets', 'codex', 'auth.json')
            ))
            self.assertTrue(os.path.exists(
                os.path.join(payload_dir, 'config', 'claude', 'settings.json')
            ))
            self.assertFalse(os.path.exists(
                os.path.join(payload_dir, 'config', 'claude', '.credentials.json')
            ))
            self.assertTrue(os.path.exists(
                os.path.join(payload_dir, 'secrets', 'claude', '.credentials.json')
            ))
            self.assertTrue(os.path.exists(
                os.path.join(payload_dir, 'secrets', 'opencode', 'auth.json')
            ))
            self.assertTrue(os.path.exists(
                os.path.join(payload_dir, 'config', 'gh', 'config.yml')
            ))
            self.assertFalse(os.path.exists(
                os.path.join(payload_dir, 'config', 'gh', 'hosts.yml')
            ))
            self.assertTrue(os.path.exists(
                os.path.join(payload_dir, 'secrets', 'gh', 'hosts.yml')
            ))

    def test_specified_agent_file_uses_canonical_target_name(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as payload_dir:
            source = os.path.join(home, 'mounted-secret.txt')
            with open(source, 'w', encoding='utf-8') as file_obj:
                file_obj.write('{"token":"secret"}\n')
            os.chmod(source, 0o600)

            config = SetupConfig(
                host='10.0.0.10',
                username='agentuser',
                system_type='server_dev',
                agent_tools=['codex'],
                agent_auth_files=[['codex', source]],
                copy_agent_keys=True,
            )

            with patch.dict(os.environ, {'HOME': home, 'SUDO_USER': ''}):
                prepare_agent_payload(config, payload_dir)

            canonical = os.path.join(payload_dir, 'secrets', 'codex', 'auth.json')
            self.assertTrue(os.path.isfile(canonical))
            with open(canonical, encoding='utf-8') as file_obj:
                self.assertEqual(file_obj.read(), '{"token":"secret"}\n')

    def test_stale_codex_source_warns_without_printing_tokens(self):
        with (
            tempfile.TemporaryDirectory() as home,
            tempfile.TemporaryDirectory() as payload_dir,
        ):
            source = os.path.join(home, 'codex-auth.json')
            with open(source, 'w', encoding='utf-8') as file_obj:
                json.dump(
                    {
                        'auth_mode': 'chatgpt',
                        'last_refresh': '2020-01-01T00:00:00Z',
                        'tokens': {'refresh_token': 'never-print-this-token'},
                    },
                    file_obj,
                )
            os.chmod(source, 0o600)
            config = SetupConfig(
                host='10.0.0.10',
                username='agentuser',
                system_type='server_dev',
                agent_tools=['codex'],
                agent_auth_files=[['codex', source]],
                copy_agent_keys=True,
            )

            with (
                patch.dict(os.environ, {'HOME': home, 'SUDO_USER': ''}),
                patch('builtins.print') as output,
            ):
                prepare_agent_payload(config, payload_dir)

            rendered = '\n'.join(str(call.args[0]) for call in output.call_args_list)
            self.assertIn('last refresh was 2020-01-01T00:00:00Z', rendered)
            self.assertNotIn('never-print-this-token', rendered)

    def test_rejects_symlinked_agent_config_file(self):
        with (
            tempfile.TemporaryDirectory() as home,
            tempfile.TemporaryDirectory() as payload_dir,
        ):
            codex_dir = os.path.join(home, '.codex')
            os.makedirs(codex_dir)
            outside = os.path.join(home, 'outside-config.toml')
            with open(outside, 'w', encoding='utf-8') as file_obj:
                file_obj.write('secret = "must-not-stage"\n')
            os.symlink(outside, os.path.join(codex_dir, 'config.toml'))
            config = SetupConfig(
                host='10.0.0.10',
                username='agentuser',
                system_type='server_dev',
                agent_tools=['codex'],
                copy_agent_config=True,
            )

            with patch.dict(os.environ, {'HOME': home, 'SUDO_USER': ''}):
                with self.assertRaisesRegex(ValueError, 'symlinked source path'):
                    prepare_agent_payload(config, payload_dir)

            self.assertFalse(
                os.path.exists(
                    os.path.join(payload_dir, 'config', 'codex', 'config.toml')
                )
            )

    def test_rejects_symlinks_nested_in_agent_config_directory(self):
        with (
            tempfile.TemporaryDirectory() as home,
            tempfile.TemporaryDirectory() as payload_dir,
        ):
            opencode_dir = os.path.join(home, '.config', 'opencode')
            os.makedirs(os.path.join(opencode_dir, 'skills'))
            outside_dir = os.path.join(home, 'outside-skills')
            os.makedirs(outside_dir)
            with open(
                os.path.join(outside_dir, 'SKILL.md'),
                'w',
                encoding='utf-8',
            ) as file_obj:
                file_obj.write('must not stage\n')
            os.symlink(outside_dir, os.path.join(opencode_dir, 'skills', 'linked'))
            config = SetupConfig(
                host='10.0.0.10',
                username='agentuser',
                system_type='server_dev',
                agent_tools=['opencode'],
                copy_agent_config=True,
            )

            with patch.dict(os.environ, {'HOME': home, 'SUDO_USER': ''}):
                with self.assertRaisesRegex(ValueError, 'symlinked source path'):
                    prepare_agent_payload(config, payload_dir)

    def test_rejects_symlinked_agent_config_directory(self):
        with (
            tempfile.TemporaryDirectory() as home,
            tempfile.TemporaryDirectory() as payload_dir,
        ):
            outside_dir = os.path.join(home, 'outside-opencode')
            os.makedirs(outside_dir)
            config_root = os.path.join(home, '.config')
            os.makedirs(config_root)
            os.symlink(outside_dir, os.path.join(config_root, 'opencode'))
            config = SetupConfig(
                host='10.0.0.10',
                username='agentuser',
                system_type='server_dev',
                agent_tools=['opencode'],
                copy_agent_config=True,
            )

            with patch.dict(os.environ, {'HOME': home, 'SUDO_USER': ''}):
                with self.assertRaisesRegex(ValueError, 'symlinked source path'):
                    prepare_agent_payload(config, payload_dir)


if __name__ == '__main__':
    unittest.main()
