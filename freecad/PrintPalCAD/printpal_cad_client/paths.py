"""Where the shared PrintPal data lives. One location per user, shared by every
CAD app, so the engine is installed once and one sign-in covers all plugins."""
import json
import os
import platform
import sys

DEFAULT_BASE_URL = 'https://printpal.io'


def data_root():
    override = os.environ.get('PRINTPAL_DATA_DIR')
    if override:
        return override
    home = os.path.expanduser('~')
    if sys.platform == 'darwin':
        return os.path.join(home, 'Library', 'Application Support', 'PrintPal')
    if os.name == 'nt':
        return os.path.join(os.environ.get('APPDATA') or os.path.join(home, 'AppData', 'Roaming'), 'PrintPal')
    return os.path.join(os.environ.get('XDG_DATA_HOME') or os.path.join(home, '.local', 'share'), 'printpal')


def engine_root():
    return os.path.join(data_root(), 'cad-engine')


def credentials_path():
    return os.path.join(data_root(), 'credentials.json')


def ensure_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def platform_tag():
    machine = platform.machine().lower()
    arch = 'arm64' if machine in ('arm64', 'aarch64') else 'x86_64' if machine in ('x86_64', 'amd64') else machine
    if sys.platform == 'darwin':
        return f'macos-{arch}'
    if os.name == 'nt':
        return f'windows-{arch}'
    return f'linux-{arch}'


def _config():
    try:
        with open(os.path.join(data_root(), 'config.json'), encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def base_url():
    """printpal.io, unless a developer points the plugins at a local server
    (PRINTPAL_BASE_URL, or base_url in config.json). Only https URLs and
    plain http on this machine are accepted."""
    value = (os.environ.get('PRINTPAL_BASE_URL') or _config().get('base_url') or DEFAULT_BASE_URL).strip().rstrip('/')
    if value.startswith('https://'):
        return value
    for local in ('http://localhost', 'http://127.0.0.1'):
        if value == local or value.startswith(local + ':') or value.startswith(local + '/'):
            return value
    return DEFAULT_BASE_URL
