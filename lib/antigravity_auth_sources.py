"""Name-only Antigravity authentication source probe shared with remote scripts. Keep this stdlib-only."""

from __future__ import annotations

import json
import os
import re
import shlex
import stat


ANTIGRAVITY_AUTH_ENVIRONMENT = (
    'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GOOGLE_APPLICATION_CREDENTIALS',
    'GOOGLE_GEMINI_BASE_URL', 'GOOGLE_CLOUD_PROJECT', 'GOOGLE_CLOUD_LOCATION',
    'GOOGLE_CLOUD_QUOTA_PROJECT', 'GOOGLE_GENAI_USE_VERTEXAI',
    'GOOGLE_GENAI_USE_ENTERPRISE', 'GCLOUD_PROJECT', 'CLOUDSDK_CORE_PROJECT',
    'GEMINI_HOME', 'AGY_ADC_AUTH', 'AGY_ACP_CCPA_PROJECT',
    'AGY_ACP_ENABLE_OAUTH', 'AGY_ACP_FORCE_FILE_STORAGE',
    'AGY_CLI_DISABLE_AUTO_UPDATE',
)
ANTIGRAVITY_AUTH_ENVIRONMENT_PREFIXES = ('AGY_LLM_GATEWAY_',)
# CLI and config settings that change billing, credentials, endpoints or sign-in.
ANTIGRAVITY_CLI_AUTH_SETTINGS = (
    'modelProvider', 'gcp', 'useG1Credits', 'customModelsConfig', 'sandboxProxy',
)
ANTIGRAVITY_CONFIG_AUTH_SETTINGS = ('enableAdc',)
ANTIGRAVITY_ADMIN_SETTINGS_PATH = '/etc/antigravity/admin_settings.json'
ANTIGRAVITY_T3_AUTH_METHODS = (
    'oauth-personal', 'oauth-business', 'gemini-api-key', 'agent-platform',
)
_MAX_SOURCE_BYTES = 4 * 1024 * 1024
_MAX_ENV_NAME_LENGTH = 128
_ENVIRONMENT_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_AUTH_ENVIRONMENT = frozenset(ANTIGRAVITY_AUTH_ENVIRONMENT)
_CLI_AUTH_SETTINGS = frozenset(ANTIGRAVITY_CLI_AUTH_SETTINGS)
_CONFIG_AUTH_SETTINGS = frozenset(ANTIGRAVITY_CONFIG_AUTH_SETTINGS)
_ALL_AUTH_SETTINGS = _CLI_AUTH_SETTINGS | _CONFIG_AUTH_SETTINGS
_T3_AUTH_METHODS = frozenset(ANTIGRAVITY_T3_AUTH_METHODS)
# Malformed, oversized, or deeply nested sources are reported, not raised.
_SOURCE_ERRORS = (OSError, UnicodeDecodeError, ValueError, RecursionError)
_SOURCE_LABELS = {
    'process_environment': 'Current process environment',
    'cli_settings': 'Antigravity CLI settings',
    'config_settings': 'Antigravity config',
    'admin_settings': 'Antigravity admin settings',
    'byok_secrets': 'Antigravity App BYOK secrets',
    't3_service_env': 'T3 service.env',
    't3_service_unit': 'T3 service unit',
    'user_environment': 'user environment.d',
    't3_instance': 'T3 instance',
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


def _is_auth_env_name(name):
    return (
        isinstance(name, str)
        and len(name) <= _MAX_ENV_NAME_LENGTH
        and (
            name in _AUTH_ENVIRONMENT
            or (
                bool(_ENVIRONMENT_NAME.fullmatch(name))
                and name.startswith(ANTIGRAVITY_AUTH_ENVIRONMENT_PREFIXES)
            )
        )
    )


def antigravity_auth_env_names(names):
    """Return sorted Antigravity auth or routing environment variable names."""
    return sorted({name for name in names if _is_auth_env_name(name)})


def _setting_active(key, value):
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list)):
        return bool(value)
    return key in _ALL_AUTH_SETTINGS


def _json_settings_finding(source, path, allowed_keys):
    text = _read_text(path)
    if text is None:
        return None
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError('settings must be a JSON object')
    settings = sorted(
        key for key in allowed_keys
        if key in value and _setting_active(key, value[key])
    )
    return {'source': source, 'path': path, 'settings': settings} if settings else None


def _admin_settings_finding(source, path):
    text = _read_text(path)
    if text is None:
        return None
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError('admin settings must be a JSON object')
    return {'source': source, 'path': path, 'configured': True} if value else None


def _byok_secrets_finding(source, path):
    """Report BYOK secrets file presence without opening or reading it."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('not a regular file')
    return {'source': source, 'path': path, 'present': True}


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
    names = antigravity_auth_env_names(parser(text))
    return {'source': source, 'path': path, 'environment': names} if names else None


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
        if (
            not isinstance(instance, dict)
            or instance.get('driver') != 'antigravity'
            or instance.get('enabled') is False
        ):
            continue
        environment = instance.get('environment')
        config = instance.get('config')
        config = config if isinstance(config, dict) else {}
        finding = {
            'source': 't3_instance',
            'instance': str(instance_id),
            'path': path,
            'environment': antigravity_auth_env_names(
                entry.get('name') for entry in environment if isinstance(entry, dict)
            ) if isinstance(environment, list) else [],
        }
        auth_method = config.get('authMethod')
        if isinstance(auth_method, str) and auth_method.strip() and auth_method.strip() != 'oauth-personal':
            method = auth_method.strip()
            finding['auth_method'] = method if method in _T3_AUTH_METHODS else 'custom'
        api_key = config.get('apiKey')
        if (isinstance(api_key, str) and api_key.strip()) or (isinstance(api_key, dict) and bool(api_key)):
            finding['api_key'] = True
        gcp_project = config.get('gcpProject')
        gcp_location = config.get('gcpLocation')
        if (
            (isinstance(gcp_project, str) and gcp_project.strip())
            or (isinstance(gcp_location, str) and gcp_location.strip())
        ):
            finding['gcp_configured'] = True
        binary_path = config.get('binaryPath')
        if isinstance(binary_path, str) and binary_path.strip():
            finding['custom_binary_path'] = True
        custom_models = config.get('customModels')
        if isinstance(custom_models, list) and bool(custom_models):
            finding['custom_models'] = True
        if any((
            finding['environment'],
            'auth_method' in finding,
            finding.get('api_key'),
            finding.get('gcp_configured'),
            finding.get('custom_binary_path'),
            finding.get('custom_models'),
        )):
            findings.append(finding)
    return findings


def inspect_antigravity_auth_sources(
    home, gemini_home=None, admin_settings_path=ANTIGRAVITY_ADMIN_SETTINGS_PATH, *, include_environment=True,
):
    """Report Antigravity credential and routing sources without exposing values.

    Remote auth status reports its process environment separately. A source that
    cannot be parsed is reported as unreadable because Antigravity may still apply it.
    """
    selected_gemini_home = gemini_home or os.environ.get('GEMINI_HOME') or os.path.join(home, '.gemini')
    unit_dir = os.path.join(home, '.config', 'systemd', 'user')
    findings = []
    if include_environment:
        names = antigravity_auth_env_names(name for name, value in os.environ.items() if value)
        if names:
            findings.append({'source': 'process_environment', 'environment': names})
    findings.extend((
        _inspect(
            'cli_settings',
            os.path.join(selected_gemini_home, 'antigravity-cli', 'settings.json'),
            _json_settings_finding,
            ANTIGRAVITY_CLI_AUTH_SETTINGS,
        ),
        _inspect(
            'config_settings',
            os.path.join(selected_gemini_home, 'config', 'config.json'),
            _json_settings_finding,
            ANTIGRAVITY_CONFIG_AUTH_SETTINGS,
        ),
        _inspect('admin_settings', admin_settings_path, _admin_settings_finding),
        _inspect(
            'byok_secrets',
            os.path.join(home, '.config', 'antigravity', 'byok-secrets.json'),
            _byok_secrets_finding,
        ),
        _inspect('t3_service_env', os.path.join(home, '.t3', 'service.env'), _environment_finding, _dotenv_names),
        _inspect(
            't3_service_unit',
            os.path.join(unit_dir, 't3code.service'),
            _environment_finding,
            _unit_environment_names,
        ),
        *_inspect_directory(
            't3_service_unit',
            os.path.join(unit_dir, 't3code.service.d'),
            '.conf',
            _environment_finding,
            _unit_environment_names,
        ),
        *_inspect_directory(
            'user_environment',
            os.path.join(home, '.config', 'environment.d'),
            '.conf',
            _environment_finding,
            _dotenv_names,
        ),
    ))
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


def describe_antigravity_auth_source(finding):
    """Return one operator label without values, tolerating a malformed remote report."""
    if not isinstance(finding, dict):
        return 'unrecognized source report'
    source = finding.get('source')
    label = (_SOURCE_LABELS.get(source) if isinstance(source, str) else None) or _printable(source, 40)
    if finding.get('instance'):
        label += ' ' + _printable(finding['instance'], 80)
    if finding.get('status') == 'unreadable':
        return f'{label} unreadable ({_printable(finding.get("path"))})'
    details = []
    settings = finding.get('settings')
    if isinstance(settings, list):
        details.extend(name for name in settings if isinstance(name, str) and name in _ALL_AUTH_SETTINGS)
    environment = finding.get('environment')
    if isinstance(environment, list):
        details.extend(name for name in environment if _is_auth_env_name(name))
    if finding.get('configured') is True:
        details.append('configured')
    if finding.get('present') is True:
        details.append('file present')
    auth_method = finding.get('auth_method')
    if isinstance(auth_method, str) and auth_method in _T3_AUTH_METHODS and auth_method != 'oauth-personal':
        details.append(f'authMethod={auth_method}')
    elif auth_method == 'custom':
        details.append('custom auth method')
    if finding.get('api_key') is True:
        details.append('API key configured')
    if finding.get('gcp_configured') is True:
        details.append('GCP settings configured')
    if finding.get('custom_binary_path') is True:
        details.append('custom binary path')
    if finding.get('custom_models') is True:
        details.append('custom models')
    return f'{label}: {", ".join(details) or "unrecognized override"}'
