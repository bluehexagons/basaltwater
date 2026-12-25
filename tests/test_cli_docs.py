"""Check the root CLI documentation surface without executing parser sources."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from scripts import check_cli_docs


class CliDocumentationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def write(self, path: str, source: str) -> None:
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(textwrap.dedent(source), encoding="utf-8")

    def parser(self, body: str, imports: str = "") -> None:
        self.write("basaltwater.py", imports + "\n"
                   "def create_basaltwater_parser():\n"
                   "    parser = object()\n"
                   "    subparsers = parser.add_subparsers()\n"
                   + textwrap.indent(textwrap.dedent(body), "    "))

    def test_imported_and_local_builders_aliases_and_nested_commands(self) -> None:
        self.parser('''\
            subparsers.add_parser("direct", aliases=["short"])
            add_tools(subparsers)
            ''', "from lib.tools import add_tools_subparser as add_tools\n"
            "raise AssertionError('parser source must not execute')")
        self.write("lib/tools.py", '''\
            import pwd
            raise AssertionError('builder source must not execute')
            def add_tools_subparser(root):
                _add_one(root)
                command = root.add_parser(name="tools", aliases=("tool",))
                nested = command.add_subparsers()
                for name in ["nested", "child"]:
                    nested.add_parser(name)
            def _add_one(collection):
                collection.add_parser("other")
            def unrelated(collection):
                collection.add_parser("unreachable")
            ''')
        with patch("subprocess.run", side_effect=AssertionError("No host operations")):
            self.assertEqual(check_cli_docs.root_commands(self.root),
                             {"direct", "short", "tools", "tool", "other"})

    def test_missing_commands_and_nonexempt_aliases_are_reported(self) -> None:
        self.parser('''\
            subparsers.add_parser("list", aliases=["ls", "inventory"])
            subparsers.add_parser("added")
            ''')
        self.write("docs/reference/command-line.md", "basaltw list\nbasaltw parent added\n")
        output = StringIO()
        with patch.object(check_cli_docs, "ROOT", self.root), patch.object(
            check_cli_docs, "DOC", self.root / "docs/reference/command-line.md"
        ), redirect_stdout(output):
            self.assertEqual(check_cli_docs.main(), 1)
            self.assertIn("added, inventory", output.getvalue())
            self.write("docs/reference/command-line.md",
                       "basaltw list\nbasaltw inventory\nbasaltw added\n")
            self.assertEqual(check_cli_docs.main(), 0)

    def test_unsupported_registration_fails_with_location_and_guidance(self) -> None:
        cases = [
            'subparsers.add_parser(command)',
            'subparsers.add_parser("one", aliases=ALIASES)',
            'subparsers.add_parser("one", **options)',
            'for name in ["one"]:\n    subparsers.add_parser(name)',
            'if enabled:\n    subparsers.add_parser("one")',
            'alias = subparsers\nalias.add_parser("one")',
            'register(subparsers)',
            'subparsers = other',
            'getattr(subparsers, "add_parser")("one")',
        ]
        for body in cases:
            with self.subTest(body=body):
                self.parser(body)
                with self.assertRaisesRegex(check_cli_docs.RegistrationError,
                                            r"basaltwater.py:\d+: .*extend scripts/check_cli_docs.py"):
                    check_cli_docs.root_commands(self.root)

    def test_unsupported_imported_builder_is_not_silently_omitted(self) -> None:
        self.parser('subparsers.add_parser("known")\nadd_more(subparsers)',
                    "from lib.tools import add_more")
        self.write("lib/tools.py", '''\
            def add_more(root):
                if enabled:
                    root.add_parser("hidden")
            ''')
        output = StringIO()
        with patch.object(check_cli_docs, "ROOT", self.root), redirect_stderr(output):
            self.assertEqual(check_cli_docs.main(), 1)
        self.assertIn("tools.py:3:", output.getvalue())
        self.assertIn("dynamic root registration", output.getvalue())

    def test_recursive_builder_fails(self) -> None:
        self.parser('add_more(subparsers)', "from lib.tools import add_more")
        self.write("lib/tools.py", "def add_more(root):\n    add_more(root)\n")
        with self.assertRaisesRegex(check_cli_docs.RegistrationError, "recursive parser builder"):
            check_cli_docs.root_commands(self.root)

    def test_shadowed_builder_cannot_hide_undocumented_commands(self) -> None:
        for shadow in (
            'def add_more(root):\n    root.add_parser("undocumented")',
            'add_more = lambda root: root.add_parser("undocumented")',
            'from lib.other import add_more',
        ):
            with self.subTest(shadow=shadow):
                self.parser(shadow + '\nadd_more(subparsers)', 'from lib.tools import add_more')
                self.write('lib/tools.py', 'def add_more(root):\n    root.add_parser("documented")\n')
                self.write('docs/reference/command-line.md', 'basaltw documented\n')
                output = StringIO()
                with patch.object(check_cli_docs, 'ROOT', self.root), redirect_stderr(output):
                    self.assertEqual(check_cli_docs.main(), 1)
                self.assertIn('basaltwater.py:', output.getvalue())
                self.assertIn('shadowing or rebinding', output.getvalue())

    def test_missing_or_empty_parser_cannot_pass(self) -> None:
        for source in (None, "pass", '"""No registrations yet."""'):
            with self.subTest(source=source):
                if source is not None:
                    self.parser(source)
                output = StringIO()
                with patch.object(check_cli_docs, "ROOT", self.root), redirect_stderr(output):
                    self.assertEqual(check_cli_docs.main(), 1)
                self.assertIn("CLI documentation check failed:", output.getvalue())

    @unittest.skipIf(os.name == "nt", "Runtime controller parser requires POSIX")
    def test_repository_registrations_match_runtime_parser(self) -> None:
        import basaltwater

        parser, _, _ = basaltwater.create_basaltwater_parser()
        self.assertEqual(check_cli_docs.root_commands(check_cli_docs.ROOT),
                         set(parser._subparsers._group_actions[0].choices))

    @unittest.skipIf(os.name == "nt", "Runtime controller parser requires POSIX")
    def test_lazy_root_subparsers_match_materialized_metadata_and_defer_unrelated(self) -> None:
        import argparse
        import basaltwater
        from lib import orchestrator_bootstrap

        self.assertEqual(basaltwater.LAUNCHER_NAME, orchestrator_bootstrap.LAUNCHER_NAME)

        focused, _, _ = basaltwater.create_basaltwater_parser(_command="list")
        subparsers = next(a for a in focused._actions if isinstance(a, argparse._SubParsersAction))
        choices = subparsers.choices
        lazy_help = focused.format_help()

        # Accessing one command must not materialize unrelated subparser trees.
        with patch("lib.agent.cli.add_agent_subparser", side_effect=AssertionError("agent loaded")):
            self.assertEqual(focused.parse_args(["ls"]).command, "ls")
        self.assertIn("agent", choices._loaders)
        self.assertIs(choices["list"], choices["ls"])

        # Compare every declared (name, aliases, help) against what each loader registers.
        declared_meta: dict[str, tuple[tuple[str, ...], str | None]] = {}
        for action in subparsers._choices_actions:
            parts = action.metavar.split(" (", 1)
            aliases = tuple(parts[1][:-1].split(", ")) if len(parts) == 2 else ()
            declared_meta[parts[0]] = (aliases, action.help)

        fresh, _, _ = basaltwater.create_basaltwater_parser(_command="list")
        fresh_sub = next(a for a in fresh._actions if isinstance(a, argparse._SubParsersAction))
        loaded_meta: dict[str, tuple[tuple[str, ...], str | None]] = {}
        seen_loaders: list[object] = []

        class _Recorder:
            def __init__(self, target_sub):
                self._sub = target_sub

            def register_parser(self, name, parser, *, aliases=(), deprecated=False):
                del deprecated
                # setup and patch supply their own help text in create_basaltwater_parser.
                loaded_meta[name] = (tuple(aliases), declared_meta[name][1])
                return parser

            def add_parser(self, name, *, deprecated=False, **kwargs):
                del deprecated
                aliases = tuple(kwargs.pop("aliases", ()))
                help_text = kwargs.pop("help", None)
                loaded_meta[name] = (aliases, help_text)
                return self._sub._parser_class(**kwargs)

        for loader in fresh_sub.choices._loaders.values():
            if loader in seen_loaders:
                continue
            seen_loaders.append(loader)
            builder = basaltwater._lazy(loader) if isinstance(loader, str) else loader
            builder(_Recorder(fresh_sub))

        self.assertEqual(loaded_meta, declared_meta)
        # Materializing every choice preserves identical root help text and real parsers.
        expected_names = set(declared_meta) | {
            alias for aliases, _ in declared_meta.values() for alias in aliases
        }
        materialized = dict(choices.items())
        self.assertEqual(set(materialized), expected_names)
        self.assertTrue(all(isinstance(child, argparse.ArgumentParser) for child in materialized.values()))
        self.assertEqual(focused.format_help(), lazy_help)

    def test_fast_argument_parser_and_cached_gettext_contracts(self) -> None:
        import argparse
        from lib import cli_parser

        parser = cli_parser.FastArgumentParser(prog="demo")
        with self.assertRaisesRegex(ValueError, "metavar"):
            parser.add_argument("--pair", nargs=2, metavar=("ONLY_ONE",))
        with patch.dict(os.environ, {"COLUMNS": "40"}):
            narrow = parser.format_help()
        with patch.dict(os.environ, {"COLUMNS": "120"}):
            wide = parser.format_help()
        self.assertIn("demo", narrow)
        self.assertIn("demo", wide)
        sentinel_file = StringIO()
        with patch.object(argparse.ArgumentParser, "_get_formatter", return_value="fmt") as base_fmt:
            self.assertEqual(parser._get_formatter(file=sentinel_file), "fmt")
        base_fmt.assert_called_once_with(file=sentinel_file)
        import basaltwater
        root = basaltwater._RootArgumentParser(prog="basaltw")
        with (
            patch.object(basaltwater, "_build_basaltwater_epilog", return_value="epilog"),
            patch.object(argparse.ArgumentParser, "format_help", return_value="rendered") as base_help,
        ):
            self.assertEqual(root.format_help(formatter="fmt"), "rendered")
        base_help.assert_called_once_with(formatter="fmt")

        calls: list[tuple[str | None, str]] = []

        def fake_gettext(message: str) -> str:
            calls.append((os.environ.get("LANG"), message))
            return f"[{os.environ.get('LANG')}:{message}]"

        with patch.object(argparse, "_", fake_gettext), patch.object(cli_parser, "_CACHED_ARGPARSE_GETTEXT", None):
            cli_parser.enable_cached_argparse_gettext()
            with patch.dict(os.environ, {"LANG": "en_US.UTF-8"}, clear=False):
                self.assertEqual(argparse._("options"), "[en_US.UTF-8:options]")
                self.assertEqual(argparse._("options"), "[en_US.UTF-8:options]")
            with patch.dict(os.environ, {"LANG": "fr_FR.UTF-8"}, clear=False):
                self.assertEqual(argparse._("options"), "[fr_FR.UTF-8:options]")
            self.assertEqual(calls, [("en_US.UTF-8", "options"), ("fr_FR.UTF-8", "options")])

    def test_usage_errors_point_to_the_intended_command_or_option(self) -> None:
        from lib.cli_parser import FastArgumentParser, LazySubParsersAction

        parser = FastArgumentParser(prog="demo")
        parser.add_argument("--workspace")
        commands = parser.add_subparsers(dest="command", action=LazySubParsersAction)

        def load_agent(proxy) -> None:
            nested = proxy.add_parser("agent").add_subparsers(dest="agent_command")
            doctor = nested.add_parser("doctor", aliases=["check"])
            doctor.add_argument("--capability")
            doctor.add_argument("--json", action="store_true")
            nested.add_parser("tasks")

        def load_missing(proxy) -> None:
            raise ImportError("optional group")

        commands.add_parser("agent", _loader=load_agent)
        commands.add_parser("list")
        for arguments, prog, expected in (
            (["doctor"], "demo", "Similar commands: demo agent doctor"),
            (["task"], "demo", "Similar commands: demo agent tasks"),
            (["agent", "task"], "demo agent", "Similar commands: demo agent tasks"),
            (["agent", "doctor", "--capabilty", "host"], "demo agent doctor", "Similar options: --capability"),
            (["agent", "--json", "doctor"], "demo agent doctor", "Place --json after 'demo agent doctor'"),
            (["--workspace", "x", "agent", "tasks", "--unrelated"], "demo agent tasks", None),
            (["unrelated"], "demo", None),
        ):
            with self.subTest(arguments=arguments), patch("sys.stderr", new_callable=StringIO) as stderr:
                with self.assertRaises(SystemExit) as stopped:
                    parser.parse_args(arguments)
                self.assertEqual(stopped.exception.code, 2)
                message = stderr.getvalue()
                self.assertIn(f"\n{prog}: error: ", message)
                if expected is None:
                    self.assertNotRegex(message, "Similar|Place")
                else:
                    self.assertEqual(message.splitlines()[-1], expected)
        # A group that cannot load must not hide the original usage error.
        commands.add_parser("optional", _loader=load_missing)
        with patch("sys.stderr", new_callable=StringIO) as stderr, self.assertRaises(SystemExit):
            parser.parse_args(["lists"])
        self.assertIn("invalid choice: 'lists'", stderr.getvalue())
        self.assertIn("Similar commands: demo list", stderr.getvalue())

    def test_local_timezone_prefers_localtime_symlink_before_timedatectl(self) -> None:
        from lib import system_utils

        with (
            patch.object(system_utils.os.path, "exists", return_value=False),
            patch.object(system_utils.os.path, "islink", return_value=True),
            patch.object(system_utils.os, "readlink", return_value="../usr/share/zoneinfo/Etc/UTC"),
            patch.object(system_utils.subprocess, "run", side_effect=AssertionError("timedatectl called")),
        ):
            self.assertEqual(system_utils.get_local_timezone(), "Etc/UTC")

    @unittest.skipIf(os.name == "nt", "Runtime controller parser requires POSIX")
    def test_deferred_cli_parser_constants_match_owning_modules(self) -> None:
        from desktop import client as desktop_client
        from lib import desktop_cli, manifest_init, secret_control, secret_store, sysadmin_cli, sysadmin_svc
        from lib.builds import manifest as build_manifest
        from lib.proxmox import (
            backup as proxmox_backup,
            cli as proxmox_cli,
            manage as proxmox_manage,
            migrate as proxmox_migrate,
        )

        self.assertEqual(desktop_cli._INPUT_KINDS, desktop_client.INPUT_KINDS)
        self.assertEqual(desktop_cli._WINDOW_OPERATIONS, desktop_client.WINDOW_OPERATIONS)
        self.assertEqual(manifest_init._CI_STAGES, build_manifest.CI_STAGES)
        self.assertEqual(secret_control._SECRET_KINDS, tuple(secret_store.KINDS))
        self.assertEqual(secret_control._SECRET_LEVELS, secret_store.LEVELS)
        self.assertEqual(sysadmin_cli.VALID_SVC_ACTIONS, sysadmin_svc.VALID_ACTIONS)
        self.assertEqual(proxmox_cli.DEFAULT_BACKUP_TIMEOUT, proxmox_backup.DEFAULT_BACKUP_TIMEOUT)
        self.assertEqual(proxmox_cli.DEFAULT_MIGRATION_TIMEOUT, proxmox_migrate.DEFAULT_MIGRATION_TIMEOUT)
        self.assertEqual(proxmox_cli.DEFAULT_SHUTDOWN_TIMEOUT, proxmox_migrate.DEFAULT_SHUTDOWN_TIMEOUT)
        self.assertEqual(proxmox_cli.DEFAULT_NOTIFICATION_ENDPOINT, proxmox_manage.DEFAULT_NOTIFICATION_ENDPOINT)
        self.assertEqual(proxmox_cli.DEFAULT_NOTIFICATION_MATCHER, proxmox_manage.DEFAULT_NOTIFICATION_MATCHER)
        self.assertEqual(proxmox_cli.DEFAULT_NOTIFICATION_SEVERITIES, proxmox_manage.DEFAULT_NOTIFICATION_SEVERITIES)


if __name__ == "__main__":
    unittest.main()
