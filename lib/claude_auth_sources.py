"""Name-only Claude authentication source probe shared with remote scripts. Keep this stdlib-only."""

from __future__ import annotations

import json
import os
import re
import shlex
import stat


CLAUDE_AUTH_ENVIRONMENT = (
    'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL',
    'ANTHROPIC_CUSTOM_HEADERS', 'ANTHROPIC_PROFILE',
    'ANTHROPIC_FEDERATION_RULE_ID', 'ANTHROPIC_ORGANIZATION_ID',
    'ANTHROPIC_IDENTITY_TOKEN_FILE', 'CLAUDE_CODE_OAUTH_TOKEN',
    'CLAUDE_CODE_OAUTH_REFRESH_TOKEN', 'CLAUDE_CODE_OAUTH_SCOPES',
    'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_USE_BEDROCK',
    'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY',
    'CLAUDE_CODE_USE_ANTHROPIC_AWS', 'CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD',
    'CLAUDE_CODE_USE_MANTLE', 'ANTHROPIC_AWS_API_KEY',
    'ANTHROPIC_FOUNDRY_API_KEY', 'ANTHROPIC_FOUNDRY_AUTH_TOKEN',
    'ANTHROPIC_AWS_BASE_URL', 'ANTHROPIC_BEDROCK_BASE_URL',
    'ANTHROPIC_BEDROCK_MANTLE_BASE_URL', 'ANTHROPIC_FOUNDRY_BASE_URL',
    'ANTHROPIC_GOOGLE_CLOUD_BASE_URL', 'ANTHROPIC_VERTEX_BASE_URL',
    'ANTHROPIC_WORKSPACE_ID', 'ANTHROPIC_AWS_WORKSPACE_ID',
    'ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID', 'ANTHROPIC_GOOGLE_CLOUD_PROJECT',
    'ANTHROPIC_VERTEX_PROJECT_ID', 'ANTHROPIC_FOUNDRY_RESOURCE',
    'AWS_BEARER_TOKEN_BEDROCK', 'CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST',
    # These redirect where Claude Code finds credentials or managed policy.
    'ANTHROPIC_CONFIG_DIR', 'CLAUDE_CODE_CUSTOM_OAUTH_URL',
    'CLAUDE_CODE_HOST_AUTH_ENV_VAR', 'CLAUDE_CODE_HOST_CREDS_FILE',
    'CLAUDE_CODE_MANAGED_SETTINGS_PATH', 'CLAUDE_CODE_REMOTE_SETTINGS_PATH',
    'CLAUDE_SECURESTORAGE_CONFIG_DIR',
)
# Settings keys that supply credentials or select a sign-in or provider route.
CLAUDE_AUTH_SETTINGS = (
    'apiKeyHelper', 'awsAuthRefresh', 'awsCredentialExport', 'gcpAuthRefresh',
    'enforceAnthropicSignIn', 'forceLoginGatewayUrl', 'forceLoginMethod',
    'forceLoginOrgUUID', 'inferenceIdpOidc', 'otelHeadersHelper',
)
CLAUDE_MANAGED_SETTINGS_DIR = '/etc/claude-code'
_MAX_SOURCE_BYTES = 4 * 1024 * 1024
_ENVIRONMENT_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_AUTH_ENVIRONMENT = frozenset(CLAUDE_AUTH_ENVIRONMENT)
_AUTH_SETTINGS = frozenset(CLAUDE_AUTH_SETTINGS)
# Malformed, oversized, or deeply nested sources are reported, not raised.
_SOURCE_ERRORS = (OSError, UnicodeDecodeError, ValueError, RecursionError)
_SOURCE_LABELS = {
    'user_settings': 'Claude settings',
    'managed_settings': 'managed settings',
    't3_service_env': 'T3 service.env',
    't3_service_unit': 'T3 service unit',
    'user_environment': 'user environment.d',
    't3_instance': 'T3 instance',
    't3_instance_settings': 'T3 instance settings',
}


def _read_text(path):
    """Return bounded regular-file text, or None when the file is absent."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, 'rb') as file_obj:
        if not stat.S_ISREG(os.fstat(file_obj.fileno()).st_mode):
            raise ValueError('not a regular file')
        data = file_obj.read(_MAX_SOURCE_BYTES + 1)
    if len(data) > _MAX_SOURCE_BYTES:
        raise ValueError('file exceeds the size limit')
    return data.decode('utf-8')


def _auth_names(names):
    # Claude Code reads these names case-sensitively on Linux.
    return sorted({name for name in names if isinstance(name, str) and name in _AUTH_ENVIRONMENT})


def _settings_finding(source, path):
    text = _read_text(path)
    if text is None:
        return None
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError('settings must be a JSON object')
    environment = value.get('env')
    finding = {
        'source': source,
        'path': path,
        'settings': sorted(key for key in value if key in _AUTH_SETTINGS),
        'environment': _auth_names(environment) if isinstance(environment, dict) else [],
    }
    return finding if finding['settings'] or finding['environment'] else None


def _dotenv_names(text):
    names = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith('export '):
            stripped = stripped[len('export '):].lstrip()
        name, separator, _value = stripped.partition('=')
        name = name.strip()
        if separator and _ENVIRONMENT_NAME.fullmatch(name):
            names.append(name)
    return names


def _unit_environment_names(text):
    names = []
    for line in text.splitlines():
        key, separator, value = line.strip().partition('=')
        if not separator or key.strip() != 'Environment':
            continue
        try:
            assignments = shlex.split(value)
        except ValueError:
            assignments = value.split()
        names.extend(item.partition('=')[0] for item in assignments if '=' in item)
    return names


def _environment_finding(source, path, parser):
    text = _read_text(path)
    if text is None:
        return None
    names = _auth_names(parser(text))
    return {'source': source, 'path': path, 'environment': names} if names else None


def _expand_home(path, home):
    if path == '~':
        return home
    if path.startswith('~/'):
        return os.path.join(home, path[2:])
    return path if os.path.isabs(path) else None


def _inspect(source, path, reader, *arguments):
    try:
        return reader(source, path, *arguments)
    except _SOURCE_ERRORS:
        return {'source': source, 'path': path, 'status': 'unreadable'}


def _inspect_directory(source, directory, suffix, reader, *arguments):
    try:
        entries = sorted(os.listdir(directory))
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        return [{'source': source, 'path': directory, 'status': 'unreadable'}]
    return [
        _inspect(source, os.path.join(directory, entry), reader, *arguments)
        for entry in entries if entry.endswith(suffix)
    ]


def _t3_instance_findings(home):
    path = os.path.join(home, '.t3', 'userdata', 'settings.json')
    text = _read_text(path)
    if text is None:
        return []
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError('T3 settings must be a JSON object')
    instances = value.get('providerInstances')
    if not isinstance(instances, dict):
        return []
    findings = []
    for instance_id, instance in sorted(instances.items()):
        if (not isinstance(instance, dict) or instance.get('driver') != 'claudeAgent'
                or instance.get('enabled') is False):
            continue
        environment = instance.get('environment')
        config = instance.get('config')
        config = config if isinstance(config, dict) else {}
        finding = {
            'source': 't3_instance',
            'instance': str(instance_id),
            'path': path,
            'environment': _auth_names(
                entry.get('name') for entry in environment if isinstance(entry, dict)
            ) if isinstance(environment, list) else [],
        }
        settings = None
        home_path = config.get('homePath')
        if isinstance(home_path, str) and home_path.strip():
            finding['custom_config_directory'] = True
            config_dir = _expand_home(home_path.strip(), home)
            if config_dir is not None:
                settings = _inspect(
                    't3_instance_settings', os.path.join(config_dir, 'settings.json'), _settings_finding
                )
        launch_args = config.get('launchArgs')
        if isinstance(launch_args, str) and launch_args.strip():
            finding['launch_arguments'] = True
        if finding['environment'] or finding.get('custom_config_directory') or finding.get('launch_arguments'):
            findings.append(finding)
        if settings is not None:
            findings.append({**settings, 'instance': finding['instance']})
    return findings


def inspect_claude_auth_sources(home, config_dir=None, managed_dir=CLAUDE_MANAGED_SETTINGS_DIR):
    """Report names of Claude credential and provider overrides outside the SSH environment.

    Values never leave this function. A source that cannot be parsed is reported as
    unreadable because Claude Code may still apply it.
    """
    selected_config_dir = config_dir or os.environ.get('CLAUDE_CONFIG_DIR') or os.path.join(home, '.claude')
    unit_dir = os.path.join(home, '.config', 'systemd', 'user')
    findings = [
        _inspect('user_settings', os.path.join(selected_config_dir, 'settings.json'), _settings_finding),
        _inspect('managed_settings', os.path.join(managed_dir, 'managed-settings.json'), _settings_finding),
        *_inspect_directory('managed_settings', os.path.join(managed_dir, 'managed-settings.d'), '.json',
                            _settings_finding),
        _inspect('t3_service_env', os.path.join(home, '.t3', 'service.env'), _environment_finding, _dotenv_names),
        _inspect('t3_service_unit', os.path.join(unit_dir, 't3code.service'),
                 _environment_finding, _unit_environment_names),
        *_inspect_directory('t3_service_unit', os.path.join(unit_dir, 't3code.service.d'), '.conf',
                            _environment_finding, _unit_environment_names),
        *_inspect_directory('user_environment', os.path.join(home, '.config', 'environment.d'), '.conf',
                            _environment_finding, _dotenv_names),
    ]
    try:
        findings.extend(_t3_instance_findings(home))
    except _SOURCE_ERRORS:
        findings.append({
            'source': 't3_instance',
            'path': os.path.join(home, '.t3', 'userdata', 'settings.json'),
            'status': 'unreadable',
        })
    return [finding for finding in findings if finding is not None]


def _printable(value, limit=160):
    text = ''.join(character if character.isprintable() else '?' for character in str(value))
    return text if len(text) <= limit else text[:limit - 3] + '...'


def describe_claude_auth_source(finding):
    """Return one operator label without values, tolerating a malformed remote report."""
    if not isinstance(finding, dict):
        return 'unrecognized source report'
    source = finding.get('source')
    label = (_SOURCE_LABELS.get(source) if isinstance(source, str) else None) or _printable(source, 40)
    if finding.get('instance'):
        label += ' ' + _printable(finding['instance'], 80)
    if finding.get('status') == 'unreadable':
        return f'{label} unreadable ({_printable(finding.get("path"))})'
    settings = finding.get('settings')
    environment = finding.get('environment')
    details = []
    for names, known in ((settings, _AUTH_SETTINGS), (environment, _AUTH_ENVIRONMENT)):
        if isinstance(names, list):
            details.extend(name for name in names if isinstance(name, str) and name in known)
    if finding.get('custom_config_directory') is True:
        details.append('custom config directory')
    if finding.get('launch_arguments') is True:
        details.append('launch arguments')
    return f'{label}: {", ".join(details) or "unrecognized override"}'
