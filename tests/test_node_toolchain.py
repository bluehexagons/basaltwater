"""Project runtime selection across installed Node majors and stable ranges."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from lib.agent_probe import ProbeResult
from lib.node_toolchain import (
    MAX_RELEASE_INDEX_BYTES, NODE_RELEASE_INDEX, NodeSelectionUnavailable,
    choose_node_release, fetch_node_releases, inspect_project_node, inspect_project_node_context,
    resolve_node_release, run_node_command, select_node, satisfies,
)
from lib.node_runtime_ownership import mark_runtime, runtime_lock, runtime_owner


class NodeToolchainTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.project = self.root / 'project'
        self.project.mkdir()
        (self.project / '.git').mkdir()
        self.nvm = self.root / 'nvm'
        for version in ('20.20.2', '22.23.2', '24.21.0', '26.10.0', '24.22.0',
                        '24.22.1', '24.22.2', '26.12.0', '26.12.1', '27.0.0'):
            binary = self.nvm / 'versions/node' / ('v' + version) / 'bin/node'
            binary.parent.mkdir(parents=True)
            binary.write_text(f'#!/bin/sh\nprintf "v{version}\\n"\n')
            binary.chmod(0o755)
            binary.with_name('npm').write_text('fake npm')
            binary.with_name('npm').chmod(0o755)
        (self.nvm / 'alias').mkdir()
        (self.nvm / 'alias/default').write_text('24')
        self.releases = [
            {'version': 'v20.20.2', 'lts': 'Iron'},
            {'version': 'v24.22.0', 'lts': 'Krypton'},
            {'version': 'v24.22.1', 'lts': 'Krypton'},
            {'version': 'v24.22.2', 'lts': 'Krypton'},
            {'version': 'v26.12.0', 'lts': False},
            {'version': 'v26.12.1', 'lts': False},
            {'version': 'v27.0.0', 'lts': False},
        ]
        discovery = patch('lib.node_toolchain.fetch_node_releases', return_value=self.releases)
        self.discovery = discovery.start()
        self.addCleanup(discovery.stop)

    def select(self, **kwargs):
        return select_node(str(self.project), nvm_dir=str(self.nvm), **kwargs)

    def test_pin_beats_newer_installed_runtime(self):
        (self.project / '.nvmrc').write_text('24')
        selection = self.select()
        self.assertEqual(selection.version, '24.22.2')
        self.assertEqual(selection.runtime_source, 'nvm')
        self.assertTrue(selection.source.endswith('.nvmrc'))
        (self.project / '.node-version').write_text('24.22.1')
        self.assertEqual(self.select().version, '24.22.1')
        self.assertEqual(self.select(version='26.12.1').version, '26.12.1')

    def test_nested_engines_and_nearest_pin(self):
        (self.project / '.nvmrc').write_text('20')
        child = self.project / 'frontend'
        child.mkdir()
        (child / '.node-version').write_text('24')
        (child / 'package.json').write_text(json.dumps({'engines': {'node': '^24.22.1 || >=26'}}))
        selection = select_node(str(child), nvm_dir=str(self.nvm))
        self.assertEqual(selection.version, '24.22.2')

    def test_pin_must_also_satisfy_engines(self):
        (self.project / '.node-version').write_text('20')
        (self.project / 'package.json').write_text(json.dumps({'engines': {'node': '>=24'}}))
        with patch('lib.node_toolchain.shutil.which', return_value=None):
            with self.assertRaisesRegex(ValueError, 'No installed Node matches'):
                self.select()

    def test_default_and_compatible_system_node(self):
        self.assertEqual(self.select().version, '24.22.2')
        (self.nvm / 'alias/default').unlink()
        with patch('lib.node_toolchain.shutil.which', return_value='/usr/bin/node'), patch(
            'lib.node_toolchain.run_probe', return_value=ProbeResult('v24.22.1\n')
        ):
            self.assertEqual(self.select().version, '24.22.1')

    def test_path_does_not_leak_tools_from_other_node_versions(self):
        selected = self.select(version='26')
        old = str(self.nvm / 'versions/node/v24.21.0/bin')
        environment = selected.environment({'PATH': old + os.pathsep + '/usr/bin', 'VALUE': 'kept'})
        self.assertNotIn(old, environment['PATH'])
        self.assertTrue(environment['PATH'].startswith(str(Path(selected.executable).parent)))
        self.assertEqual(environment['VALUE'], 'kept')

    def test_missing_nvm_pin_reports_compatible_path_origin_and_pin_separately(self):
        (self.project / '.nvmrc').write_text('26.13')
        (self.project / 'package.json').write_text(json.dumps({'engines': {'node': '>=26'}}))
        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                patch('lib.node_toolchain.shutil.which', return_value='/usr/bin/node'), \
                patch('lib.node_toolchain.run_probe', return_value=ProbeResult('v26.13.0\n')):
            selection = self.select()
            self.assertEqual(selection.runtime_source, 'path')
            self.assertEqual(selection.source, str(self.project / '.nvmrc'))
            for json_output in (False, True):
                with self.subTest(json=json_output), patch('sys.stdout', new_callable=io.StringIO) as output:
                    args = argparse.Namespace(node_command='status', project=str(self.project),
                                              version=None, json=json_output)
                    self.assertEqual(run_node_command(args), 0)
                    if json_output:
                        report = json.loads(output.getvalue())
                        self.assertEqual(report['runtime_source'], 'path')
                        self.assertEqual(report['source'], str(self.project / '.nvmrc'))
                    else:
                        self.assertIn('Runtime source: PATH', output.getvalue())
                        self.assertIn('Selected by ' + str(self.project / '.nvmrc'), output.getvalue())

    def test_stable_range_cases(self):
        cases = (
            ('22.23.2', '^20.19.0 || >=22.12.0', True), ('21.1.0', '^20.19.0 || >=22.12.0', False),
            ('26.10.0', '>=26.4.0 <27', True), ('27.0.0', '>=26.4.0 <27', False),
            ('22.23.2', '22.x', True), ('24.0.0', '22', False),
            ('22.23.2', '~22.23', True), ('22.24.0', '~22.23.0', False),
            ('22.23.2', '20 - 22', True), ('23.0.0', '20 - 22', False),
            ('0.2.3', '^0.2.1', True), ('0.3.0', '^0.2.1', False),
            ('0.0.2', '^0.0.1', False), ('0.2.0', '^0', True),
            ('26.10.0', '*', True), ('26.10.0', '^*', True), ('26.10.0', '~*', True),
            ('26.10.0', '<=*', True), ('26.10.0', '>*', False), ('26.10.0', '20 - *', True),
            ('22.0.0', '>20', True), ('20.20.2', '>20', False), ('22.23.2', '<=22', True),
        )
        for actual, requirement, expected in cases:
            with self.subTest(actual=actual, requirement=requirement):
                self.assertEqual(satisfies(tuple(map(int, actual.split('.'))), requirement), expected)
        for requirement in ('>=22banana', '22.0.0-beta.1', '22.23.2.4', '>=20<22', 'file:node', '22\n', ''):
            with self.subTest(requirement=requirement), self.assertRaises(ValueError):
                satisfies((22, 23, 2), requirement)

    def test_managed_install_rejects_unsupported_numeric_requests_without_preparing_nvm(self):
        for version in ("20", "22.23.4", "23", "24.22.0", "24.21", "25", "26.12.0", "26.11", "27"):
            args = argparse.Namespace(node_command="install", project=str(self.project), version=version,
                                      package_manager=[])
            with self.subTest(version=version), patch.dict(os.environ, {"NVM_DIR": str(self.nvm)}), \
                    patch("common.cachyos_development.prepare_project_node_versions") as bootstrap, \
                    patch("lib.node_toolchain.subprocess.run") as run:
                self.assertEqual(run_node_command(args), 1)
                bootstrap.assert_not_called()
                run.assert_not_called()

    def test_named_old_lts_fails_before_runtime_or_package_installs(self):
        (self.nvm / "nvm.sh").write_text("# managed NVM")
        args = argparse.Namespace(node_command="install", project=str(self.project), version="lts/iron",
                                  package_manager=["pnpm@12.6.0"])
        with patch.dict(os.environ, {"NVM_DIR": str(self.nvm)}), \
                patch("lib.node_toolchain.subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, "v27.0.0", "")) as run, patch("lib.node_toolchain.run_probe") as probe:
            self.assertEqual(run_node_command(args), 1)
            run.assert_not_called()
            probe.assert_not_called()

    def test_install_package_managers_use_selected_runtime_and_validate_before_mutation(self):
        (self.nvm / 'nvm.sh').write_text('# managed NVM')
        (self.project / 'package.json').write_text(json.dumps({'engines': {'node': '>=26'}}))
        args = argparse.Namespace(node_command='install', project=str(self.project), version='26.12.1',
                                  package_manager=['pnpm@12.6.0'])
        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), patch(
            'lib.node_toolchain.subprocess.run', side_effect=[
                subprocess.CompletedProcess([], 0, 'v26.12.1'), subprocess.CompletedProcess([], 0, '12.1.0'),
                subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 0, '12.6.0'),
            ]
        ) as run, patch('lib.node_toolchain.run_probe', return_value=ProbeResult('v26.12.1')):
            self.assertEqual(run_node_command(args), 0)
            self.assertEqual(runtime_owner(self.nvm, "26.12.1"), "project")
            installation = run.call_args_list[2]
            self.assertEqual(installation.args[0], [str(self.nvm / 'versions/node/v26.12.1/bin/npm'),
                                                  'install', '--global', '--prefix',
                                                  str(self.nvm / 'versions/node/v26.12.1'),
                                                  '--ignore-scripts=false', '--allow-scripts=pnpm', 'pnpm@12.6.0'])
            self.assertEqual(installation.kwargs['env']['npm_config_engine_strict'], 'true')
            self.assertNotEqual(installation.kwargs['cwd'], str(self.project))
            run.reset_mock()
            args.package_manager = ['pnpm@latest; touch injected']
            self.assertEqual(run_node_command(args), 1)
            run.assert_not_called()

    def test_install_prepares_missing_nvm_on_cachyos_then_installs_the_project_pin(self):
        (self.project / '.nvmrc').write_text('24')
        args = argparse.Namespace(node_command='install', project=str(self.project), version=None,
                                  package_manager=[])

        def prepare():
            script = self.nvm / 'nvm.sh'
            script.write_text('# prepared NVM')
            return script

        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                patch('lib.cachyos.is_cachyos', return_value=True), \
                patch('common.cachyos_development.prepare_project_node_versions', side_effect=prepare) as bootstrap, \
                patch('lib.node_toolchain.subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'v24.22.2')) as run, \
                patch('lib.node_toolchain.run_probe', return_value=ProbeResult('v24.22.2')):
            self.assertEqual(run_node_command(args), 0)
        bootstrap.assert_called_once_with()
        self.assertEqual(run.call_args.args[0][-2:], [str(self.nvm / 'nvm.sh'), 'v24.22.2'])
        self.assertEqual(runtime_owner(self.nvm, '24.22.2'), 'project')

    def test_install_checks_resolved_runtime_instead_of_older_compatible_inventory(self):
        (self.nvm / 'nvm.sh').write_text('# managed NVM')
        old = self.nvm / 'versions/node/v24.22.1/bin/node'
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text('#!/bin/sh\nprintf "v24.22.1\\n"\n')
        old.chmod(0o755)
        (self.project / '.nvmrc').write_text('24')
        (self.project / 'package.json').write_text(json.dumps({'engines': {'node': '<24.22.2'}}))
        args = argparse.Namespace(node_command='install', project=str(self.project), version=None,
                                  package_manager=['pnpm@10.0.0'])
        self.assertEqual(self.select().version, '24.22.1')
        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                patch('lib.node_toolchain.subprocess.run',
                      return_value=subprocess.CompletedProcess([], 0, 'v24.22.3\n')) as run, \
                patch('lib.node_toolchain.run_probe') as probe, \
                patch('sys.stderr', new_callable=io.StringIO) as error:
            self.assertEqual(run_node_command(args), 1)
            self.assertIn('Installed Node 24.22.3', error.getvalue())
            self.assertIn('<24.22.2', error.getvalue())
            self.assertEqual(run.call_count, 1)
            probe.assert_not_called()

    def test_install_rejects_invalid_resolution_missing_runtime_or_failed_probe(self):
        (self.nvm / 'nvm.sh').write_text('# managed NVM')
        args = argparse.Namespace(node_command='install', project=str(self.project), version='24',
                                  package_manager=['pnpm@10.0.0'])
        for resolved, observed in (('', None), ('N/A', None), ('v24.21.0', None),
                                   ('v24.22.0', None), ('v24.22.2', None), ('v24.22.2', 'v24.21.0')):
            with self.subTest(resolved=resolved, observed=observed), \
                    patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                    patch('lib.node_toolchain.subprocess.run',
                          return_value=subprocess.CompletedProcess([], 0, resolved)) as run, \
                    patch('lib.node_toolchain.run_probe', return_value=ProbeResult(observed or '',
                          issue=None if observed else 'probe_failed')):
                self.assertEqual(run_node_command(args), 1)
                self.assertEqual(run.call_count, 1)

    def test_install_uses_exact_resolution_even_when_a_newer_matching_runtime_exists(self):
        (self.nvm / 'nvm.sh').write_text('# managed NVM')
        (self.nvm / 'alias/lts').mkdir()
        (self.nvm / 'alias/lts/*').write_text('24')
        binary = self.nvm / 'versions/node/v24.22.1/bin/node'
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text('resolved node')
        binary.chmod(0o755)
        for version in ('24', '24.22', 'lts/*', 'node'):
            args = argparse.Namespace(node_command='install', project=str(self.project), version=version,
                                      package_manager=['pnpm@10.0.0'])
            with self.subTest(version=version), patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                    patch('lib.node_toolchain.fetch_node_releases', return_value=[
                        {'version': 'v24.22.1', 'lts': 'Krypton'},
                    ]), \
                    patch('lib.node_toolchain.subprocess.run', side_effect=[
                        subprocess.CompletedProcess([], 0, 'v24.22.1\n'),
                        subprocess.CompletedProcess([], 0, '10.0.0'),
                        subprocess.CompletedProcess([], 0),
                        subprocess.CompletedProcess([], 0, '10.0.0'),
                    ]) as run, patch('lib.node_toolchain.run_probe', return_value=ProbeResult('v24.22.1')) as probe:
                self.assertEqual(run_node_command(args), 0)
                self.assertEqual(run.call_args_list[0].args[0][-1], 'v24.22.1')
                self.assertEqual(probe.call_args.args[0], [str(binary), '--version'])
                self.assertEqual(run.call_args_list[2].args[0][0], str(binary.with_name('npm')))
                self.assertEqual(runtime_owner(self.nvm, '24.22.1'), 'project')

    def test_invalid_install_inputs_never_prepare_nvm_or_run_commands(self):
        args = argparse.Namespace(node_command='install', project=str(self.project), version='24',
                                  package_manager=[])
        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                patch('common.cachyos_development.prepare_project_node_versions') as bootstrap, \
                patch('lib.node_toolchain.subprocess.run') as run:
            for version, managers, engines in (
                ('22; injected', [], '>=22'),
                ('24', ['pnpm@latest'], '>=22'),
                ('24', [], 'invalid'),
            ):
                with self.subTest(version=version, managers=managers, engines=engines):
                    args.version, args.package_manager = version, managers
                    (self.project / 'package.json').write_text(json.dumps({'engines': {'node': engines}}))
                    self.assertEqual(run_node_command(args), 1)
            bootstrap.assert_not_called()
            run.assert_not_called()

    def test_incompatible_exact_pin_never_prepares_nvm_or_installs_runtime(self):
        (self.project / '.node-version').write_text('20.20.2')
        (self.project / 'package.json').write_text(json.dumps({'engines': {'node': '>=22'}}))
        for installed_nvm in (False, True):
            if installed_nvm:
                (self.nvm / 'nvm.sh').write_text('# existing NVM')
            for version in (None, '20.20.2', 'v20.20.2'):
                args = argparse.Namespace(node_command='install', project=str(self.project), version=version,
                                          package_manager=[])
                with self.subTest(installed_nvm=installed_nvm, version=version), \
                        patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                        patch('lib.cachyos.is_cachyos', return_value=True), \
                        patch('lib.node_toolchain.shutil.which', return_value=None), \
                        patch('common.cachyos_development.prepare_project_node_versions',
                              return_value=self.nvm / 'nvm.sh') as bootstrap, \
                        patch('lib.node_toolchain.subprocess.run',
                              return_value=subprocess.CompletedProcess([], 0)) as run:
                    self.assertEqual(run_node_command(args), 1)
                    bootstrap.assert_not_called()
                    run.assert_not_called()
                    self.assertIsNone(runtime_owner(self.nvm, '20.20.2'))

    def test_missing_nvm_on_other_hosts_and_preparation_failure_stop_runtime_install(self):
        args = argparse.Namespace(node_command='install', project=str(self.project), version='24',
                                  package_manager=[])
        for cachyos, failure in ((False, None), (True, RuntimeError('NVM installation failed'))):
            with self.subTest(cachyos=cachyos), patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                    patch('lib.cachyos.is_cachyos', return_value=cachyos), \
                    patch('common.cachyos_development.prepare_project_node_versions', side_effect=failure) as bootstrap, \
                    patch('lib.node_toolchain.subprocess.run') as run:
                self.assertEqual(run_node_command(args), 1)
                self.assertEqual(bootstrap.call_count, int(cachyos))
                run.assert_not_called()

    def test_existing_custom_nvm_and_read_only_commands_never_prepare_nvm(self):
        (self.project / '.nvmrc').write_text('24')
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}))
            bootstrap = stack.enter_context(patch('common.cachyos_development.prepare_project_node_versions'))
            stack.enter_context(patch('lib.node_toolchain.subprocess.run',
                                     return_value=subprocess.CompletedProcess([], 0, 'v24.22.2')))
            stack.enter_context(patch('lib.node_toolchain.run_probe', return_value=ProbeResult('v24.22.2')))
            for command in ('status', 'env', 'doctor', 'exec'):
                args = argparse.Namespace(node_command=command, project=str(self.project), version=None,
                                          json=True, argv=['--', 'node', '--version'])
                self.assertEqual(run_node_command(args), 0)
            (self.nvm / 'nvm.sh').write_text('# existing custom NVM')
            args = argparse.Namespace(node_command='install', project=str(self.project), version=None,
                                      package_manager=[])
            self.assertEqual(run_node_command(args), 0)
            bootstrap.assert_not_called()

    def test_project_doctor_uses_selected_tools_without_inherited_code_or_project_policy(self):
        (self.project / '.nvmrc').write_text('24')
        (self.project / 'package.json').write_text(json.dumps({'engines': {'npm': '>=11.18.0'}}))
        probes = []

        def probe(command, **options):
            probes.append(options['cwd'])
            self.assertTrue(Path(options['cwd']).is_dir())
            self.assertNotEqual(options['cwd'], str(self.project))
            self.assertIn('v24.22.2/bin', command[0])
            self.assertEqual(command[1:], ['--version'])
            self.assertEqual(options['timeout'], 10)
            self.assertEqual(options['max_bytes'], 4096)
            self.assertEqual(options['env']['COREPACK_ENABLE_NETWORK'], '0')
            user_config = Path(options['env']['NPM_CONFIG_USERCONFIG'])
            global_config = Path(options['env']['NPM_CONFIG_GLOBALCONFIG'])
            self.assertNotEqual(user_config, global_config)
            for config in (user_config, global_config):
                self.assertEqual(config.parent, Path(options['cwd']))
                self.assertEqual(config.read_text(), '')
            self.assertEqual(options['env']['HOME'], options['cwd'])
            self.assertEqual(options['env']['NPM_CONFIG_UPDATE_NOTIFIER'], 'false')
            self.assertNotIn('NODE_OPTIONS', options['env'])
            self.assertNotIn('PRIVATE_TOKEN', options['env'])
            return ProbeResult('v24.22.2' if Path(command[0]).name == 'node' else '11.19.0')

        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm), 'NODE_OPTIONS': '--require=./project-code.js', 'PRIVATE_TOKEN': 'secret'}), \
                patch('lib.node_toolchain.run_probe', side_effect=probe) as run:
            result = inspect_project_node(str(self.project))
        self.assertTrue(result['healthy'])
        self.assertEqual(result['selection']['version'], '24.22.2')
        self.assertEqual(result['npm_requirement'], '>=11.18.0')
        self.assertEqual(run.call_count, 3)
        self.assertTrue(all(not Path(directory).exists() for directory in probes))

    def test_project_doctor_detects_wrong_binary_npm_engines_and_failed_probes(self):
        (self.project / '.nvmrc').write_text('24')
        (self.project / 'package.json').write_text(json.dumps({'engines': {'npm': '>=11.18.0'}}))
        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), patch(
            'lib.node_toolchain.run_probe', side_effect=[
                ProbeResult('v24.22.2'), ProbeResult('v24.21.0'), ProbeResult('10.9.0'),
            ]
        ):
            result = inspect_project_node(str(self.project))
        self.assertFalse(result['healthy'])
        self.assertEqual(result['issues'], ['project_node_version_mismatch', 'project_node_unsupported',
                                            'project_npm_engine_mismatch'])
        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), patch(
            'lib.node_toolchain.run_probe', side_effect=[
                ProbeResult('v24.22.2'), ProbeResult(issue='probe_unavailable'), ProbeResult(issue='probe_unavailable'),
            ]
        ):
            result = inspect_project_node(str(self.project))
        self.assertEqual(result['issues'], ['project_node_unusable', 'project_npm_unusable'])

    def test_wrong_nvm_executable_blocks_exact_and_range_selections(self):
        binary = self.nvm / 'versions/node/v24.22.2/bin/node'
        binary.write_text('#!/bin/sh\nprintf "v24.22.1\\n"\n')
        for requirement in ('24.22.2', '^24.22.1'):
            (self.project / '.nvmrc').write_text(requirement)
            with self.subTest(requirement=requirement), patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                    patch('lib.node_toolchain.shutil.which') as fallback, \
                    patch('lib.node_toolchain.subprocess.run') as execute:
                report = inspect_project_node_context(str(self.project))
                self.assertEqual(report['issues'], ['project_node_version_mismatch'])
                self.assertIsNone(report['selection'])
                for command in ('status', 'env', 'exec', 'doctor'):
                    args = argparse.Namespace(node_command=command, project=str(self.project), version=None,
                                              json=True, argv=['--', 'node', 'project-code.js'])
                    self.assertEqual(run_node_command(args), 2)
                fallback.assert_not_called()
                execute.assert_not_called()

    def test_project_doctor_system_selection_also_probes_outside_inherited_configuration(self):
        (self.nvm / 'alias/default').unlink()

        def probe(command, **options):
            self.assertNotEqual(options['cwd'], str(self.project))
            self.assertTrue(Path(options['cwd']).is_dir())
            self.assertNotIn('NODE_OPTIONS', options['env'])
            self.assertNotIn('LD_PRELOAD', options['env'])
            return ProbeResult('v24.22.1' if command[0].endswith('/node') else '11.19.0')

        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm), 'NODE_OPTIONS': '--require=project.js', 'LD_PRELOAD': '/private'}), \
                patch('lib.node_toolchain.shutil.which', return_value='/usr/bin/node'), \
                patch('lib.node_toolchain.run_probe', side_effect=probe) as run, \
                patch('lib.node_toolchain.runtime_owner', return_value='automatic') as owner:
            result = inspect_project_node(str(self.project))
        self.assertTrue(result['healthy'])
        self.assertEqual(result['selection']['runtime_source'], 'path')
        self.assertIsNone(result['maintenance_owner'])
        owner.assert_not_called()
        self.assertEqual(run.call_count, 3)

    def test_missing_runtime_keeps_pin_and_engine_context_without_installation(self):
        (self.project / '.nvmrc').write_text('28')
        (self.project / 'package.json').write_text(json.dumps({'engines': {'node': '>=28', 'npm': '>=12'}}))
        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                patch('lib.node_toolchain.shutil.which', return_value='/usr/bin/node'), \
                patch('lib.node_toolchain.run_probe', return_value=ProbeResult('v24.21.0')), \
                patch('lib.node_toolchain.subprocess.run') as execute, \
                patch('lib.node_toolchain.mark_runtime') as mark:
            result = inspect_project_node_context(str(self.project))
        self.assertFalse(result['healthy'])
        self.assertIsNone(result['selection'])
        self.assertEqual(result['issues'], ['project_node_unavailable'])
        self.assertEqual(result['tools'], {'node': None, 'npm': None})
        self.assertEqual(result['npm_requirement'], '>=12')
        self.assertEqual(result['metadata'], {'pin': '28', 'pin_source': str(self.project / '.nvmrc'),
                                             'pin_status': 'present', 'node_requirement': '>=28'})
        execute.assert_not_called()
        mark.assert_not_called()

    def test_absent_pin_is_explicit_and_diagnosis_does_not_change_shell_or_alias(self):
        (self.project / 'package.json').write_text(json.dumps({'engines': {'node': '>=26'}}))
        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm), 'PATH': '/fixture/other-node'}), \
                patch('lib.node_toolchain.run_probe', side_effect=[
                    ProbeResult('v26.12.1'), ProbeResult('v26.12.1'), ProbeResult('12.1.0'),
                ]):
            before = dict(os.environ)
            result = inspect_project_node_context(str(self.project))
            self.assertEqual(dict(os.environ), before)
        self.assertTrue(result['healthy'])
        self.assertEqual(result['metadata']['pin_status'], 'absent')
        self.assertIsNone(result['metadata']['pin_source'])
        self.assertEqual(result['selection']['source'], 'package.json engines')
        self.assertEqual(result['selection']['version'], '26.12.1')
        self.assertEqual((self.nvm / 'alias/default').read_text(), '24')

    def test_runtime_inventory_limit_and_failed_version_probes_remain_unqualified(self):
        (self.project / '.nvmrc').write_text('24')
        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                patch('lib.node_toolchain.MAX_RUNTIME_ENTRIES', 2), \
                patch('lib.node_toolchain.run_probe') as probe:
            result = inspect_project_node_context(str(self.project))
        self.assertEqual(result['issues'], ['project_node_inventory_limit'])
        self.assertIsNone(result['selection'])
        probe.assert_not_called()
        for issue in ('probe_timeout', 'probe_output_limit', 'probe_failed'):
            with self.subTest(issue=issue), patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                    patch('lib.node_toolchain.run_probe', return_value=ProbeResult(issue=issue)):
                result = inspect_project_node_context(str(self.project))
            self.assertFalse(result['healthy'])
            self.assertEqual(result['issues'], ['project_node_unusable'])
            self.assertEqual(result['tools'], {'node': None, 'npm': None})


    def test_every_selection_path_filters_policy_without_rewriting_generic_ranges(self):
        with patch('lib.node_toolchain.shutil.which', return_value=None):
            for request in ('*', 'node', 'stable', '>=20', '^22 || >=24'):
                with self.subTest(request=request):
                    self.assertEqual(self.select(version=request).version, '26.12.1')
            for request in ('22', '25', '27', '24.22.0', '26.12.0'):
                with self.subTest(request=request), self.assertRaisesRegex(NodeSelectionUnavailable, 'managed policy'):
                    self.select(version=request)
        (self.nvm / 'alias/default').write_text('22')
        with patch('lib.node_toolchain.shutil.which', return_value=None), self.assertRaises(NodeSelectionUnavailable):
            self.select()

    def test_unsupported_path_pin_cannot_status_env_exec_or_doctor(self):
        for request, observed in (('22', 'v22.23.2'), ('27', 'v27.0.0'), ('24.22.0', 'v24.22.0')):
            (self.project / '.nvmrc').write_text(request)
            for command in ('status', 'env', 'exec', 'doctor'):
                args = argparse.Namespace(node_command=command, project=str(self.project), version=None,
                                          json=True, argv=['--', 'node', 'project-code.js'])
                with self.subTest(request=request, command=command), \
                        patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                        patch('lib.node_toolchain.shutil.which', return_value='/usr/bin/node'), \
                        patch('lib.node_toolchain.run_probe', return_value=ProbeResult(observed)), \
                        patch('lib.node_toolchain.subprocess.run') as run:
                    self.assertEqual(run_node_command(args), 2)
                    run.assert_not_called()

    def test_alias_chains_cycles_and_missing_aliases_are_read_only(self):
        aliases = self.nvm / 'alias/lts'
        aliases.mkdir()
        (self.nvm / 'alias/default').write_text('lts/krypton')
        (aliases / 'krypton').write_text('24')
        self.assertEqual(self.select().version, '24.22.2')
        for value in ('lts/missing', 'default'):
            (aliases / 'krypton').write_text(value)
            with self.subTest(value=value), self.assertRaises(NodeSelectionUnavailable):
                self.select()
        (aliases / 'krypton').write_text('22')
        with patch('lib.node_toolchain.shutil.which', return_value=None), self.assertRaises(NodeSelectionUnavailable):
            self.select()

    def test_release_choice_intersects_policy_metadata_and_engines(self):
        with patch('lib.node_toolchain.fetch_node_releases', side_effect=AssertionError('exact pins are offline')):
            self.assertEqual(resolve_node_release('26.12.1', engines='>=26'), 'v26.12.1')
        releases = self.releases + [{'version': 'v28.0.0', 'lts': 'Future'}]
        for request, engines, expected in (
            ('node', None, 'v26.12.1'), ('stable', None, 'v26.12.1'),
            ('lts/*', None, 'v24.22.2'), ('lts/krypton', None, 'v24.22.2'),
            ('24.22', '<24.22.2', 'v24.22.1'),
        ):
            with self.subTest(request=request, engines=engines):
                self.assertEqual(choose_node_release(releases, request, engines=engines), expected)
        for request, engines in (('lts/iron', None), ('24', '>=26'), ('24', '<24.22.1')):
            with self.subTest(request=request, engines=engines), self.assertRaises(NodeSelectionUnavailable):
                choose_node_release(releases, request, engines=engines)

    def test_failed_resolution_cannot_bootstrap_install_or_claim_cached_targets(self):
        mark_runtime(self.nvm, '24.22.1', owner='automatic')
        for request, engines, releases in (
            ('lts/iron', None, self.releases), ('24', '>=26', self.releases),
            ('node', None, [{'version': 'v27.0.0', 'lts': False}]),
            ('node', None, [{'version': 'v24.22.1-rc.1', 'lts': False}]),
            ('node', None, [{'version': 'N/A', 'lts': False}]),
        ):
            (self.project / 'package.json').write_text(json.dumps({'engines': {'node': engines} if engines else {}}))
            args = argparse.Namespace(node_command='install', project=str(self.project), version=request,
                                      package_manager=['pnpm@12.6.0'])
            with self.subTest(request=request, engines=engines, releases=releases), \
                    patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                    patch('lib.node_toolchain.fetch_node_releases', return_value=releases), \
                    patch('common.cachyos_development.prepare_project_node_versions') as bootstrap, \
                    patch('lib.node_toolchain.subprocess.run') as run:
                self.assertEqual(run_node_command(args), 1)
                bootstrap.assert_not_called()
                run.assert_not_called()
                self.assertEqual(runtime_owner(self.nvm, '24.22.1'), 'automatic')
                self.assertTrue((self.nvm / 'versions/node/v22.23.2/bin/node').is_file())

    def test_exact_resolved_cached_target_is_protected_before_nvm_mutation(self):
        (self.nvm / 'nvm.sh').write_text('# managed NVM')
        (self.project / 'package.json').write_text(json.dumps({'engines': {'node': '<24.22.2'}}))
        for version in ('24.22.1', '24.22.2'):
            mark_runtime(self.nvm, version, owner='automatic')
        args = argparse.Namespace(node_command='install', project=str(self.project), version='24', package_manager=[])

        def install(argv, **_options):
            self.assertEqual(argv[-1], 'v24.22.1')
            self.assertIn('nvm install -b "$2"', argv[4])
            self.assertEqual(runtime_owner(self.nvm, '24.22.1'), 'project')
            self.assertEqual(runtime_owner(self.nvm, '24.22.2'), 'automatic')
            return subprocess.CompletedProcess(argv, 0, 'v24.22.1', '')

        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                patch('lib.node_toolchain.subprocess.run', side_effect=install), \
                patch('lib.node_toolchain.run_probe', return_value=ProbeResult('v24.22.1')):
            self.assertEqual(run_node_command(args), 0)

    def test_project_install_recovers_partial_prefix_under_the_shared_lock(self):
        (self.nvm / 'nvm.sh').write_text('# managed NVM')
        target = self.nvm / 'versions/node/v26.13.0'
        (target / 'lib').mkdir(parents=True)
        (target / 'lib/global-tool').write_text('keep')
        args = argparse.Namespace(node_command='install', project=str(self.project),
                                  version='26.13.0', package_manager=[])

        def install(argv, **_options):
            self.assertIn('nvm install -b "$2"', argv[4])
            self.assertFalse(target.exists())
            with self.assertRaisesRegex(ValueError, 'operation is active'):
                with runtime_lock(self.nvm):
                    self.fail('extraction was not locked')
            (target / 'bin').mkdir(parents=True)
            for tool in ('node', 'npm'):
                binary = target / 'bin' / tool
                binary.write_text('fixture')
                binary.chmod(0o755)
            return subprocess.CompletedProcess(argv, 0, 'v26.13.0', '')

        with patch.dict(os.environ, {'NVM_DIR': str(self.nvm)}), \
                patch('lib.node_toolchain.subprocess.run', side_effect=install), \
                patch('lib.node_toolchain.run_probe', return_value=ProbeResult('v26.13.0')):
            self.assertEqual(run_node_command(args), 0)
        self.assertEqual(runtime_owner(self.nvm, 'v26.13.0'), 'project')
        retained, = self.nvm.glob('.basaltwater-incomplete-*/v26.13.0/lib/global-tool')
        self.assertEqual(retained.read_text(), 'keep')

    def test_official_discovery_has_time_output_and_redirect_bounds(self):
        with patch('lib.node_toolchain.run_probe', return_value=ProbeResult(json.dumps(self.releases))) as probe:
            self.assertEqual(fetch_node_releases(), self.releases)
        self.assertIn(NODE_RELEASE_INDEX, probe.call_args.args[0])
        self.assertEqual(probe.call_args.kwargs['max_bytes'], MAX_RELEASE_INDEX_BYTES)
        self.assertEqual(probe.call_args.kwargs['timeout'], 35)
        self.assertEqual(probe.call_args.kwargs['cwd'], '/')
        for result in (ProbeResult(issue='probe_timeout'), ProbeResult(issue='probe_output_limit'),
                       ProbeResult('invalid'), ProbeResult('[]')):
            with self.subTest(result=result), patch('lib.node_toolchain.run_probe', return_value=result), \
                    self.assertRaises(ValueError):
                fetch_node_releases()

    def test_official_prereleases_are_validated_but_never_selected(self):
        releases = [
            {'version': 'v27.0.0-alpha.0.0.0', 'lts': False},
            {'version': 'v26.14.0-rc.1', 'lts': 'Lithium'},
            {'version': 'v26.13.0', 'lts': 'Lithium'},
            *self.releases,
        ]
        with patch('lib.node_toolchain.run_probe', return_value=ProbeResult(json.dumps(releases))):
            fetched = fetch_node_releases()
        self.assertEqual(choose_node_release(fetched, 'node'), 'v26.13.0')
        self.assertEqual(choose_node_release(fetched, 'lts/*'), 'v26.13.0')
        for version in ('v27.0.0-', 'v27.0.0-alpha..1', 'v27.0.0-alpha.01', 'v27.0.0;bad'):
            with self.subTest(version=version), self.assertRaises(ValueError):
                choose_node_release([{'version': version, 'lts': False}], 'node')

    def test_resolve_command_reports_exact_target_without_nvm_or_runtime_changes(self):
        (self.project / '.node-version').write_text('24')
        (self.project / 'package.json').write_text(json.dumps({'engines': {'node': '<24.22.2'}}))
        args = argparse.Namespace(node_command='resolve', project=str(self.project), version=None)
        with patch('lib.node_toolchain.subprocess.run') as run, \
                patch('lib.node_toolchain.mark_runtime') as mark, patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(run_node_command(args), 0)
        self.assertEqual(output.getvalue(), 'v24.22.1\n')
        run.assert_not_called()
        mark.assert_not_called()


if __name__ == '__main__':
    unittest.main()
