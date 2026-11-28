"""Install, check and launch the local CAD engine.

The engine needs CadQuery (OpenCascade), which no CAD app's embedded Python
can load, so it gets its own: uv (checksum-pinned below) installs a managed
CPython 3.12 and a virtual environment from the hash-locked requirements that
ship with the plugin. Everything lives in the shared data folder, so the
second CAD app on a computer reuses the first one's install.

    <data>/cad-engine/uv/<ver>/uv          package manager
    <data>/cad-engine/python/               managed CPython
    <data>/cad-engine/venvs/<lock hash>/    dependencies (CadQuery, trimesh, ...)
    <data>/cad-engine/engines/<ver>-<hash>/ engine code copied from the plugin
    <data>/cad-engine/jobs/                 programs, scratch and artifacts
"""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile

from . import locks, net, paths

UV_VERSION = '0.13.7'
# Platforms with OpenCascade (cadquery-ocp) wheels; Windows on ARM has none yet.
UV_ASSETS = {
    'macos-arm64': ('uv-aarch64-apple-darwin.tar.gz', '81b811b57e4624df7ed3aac148e0359100d9962f3d9dce00aec533dc2e086731'),
    'macos-x86_64': ('uv-x86_64-apple-darwin.tar.gz', '20c47e4c1f630b8abaff8c291fa9b9aa300fef92c4fbff95adf198b55287cda7'),
    'windows-x86_64': ('uv-x86_64-pc-windows-msvc.zip', '0cdc5b38fe5a8168ed6a25814f5ba43c21d313dd3187314fccb37b7cec46e021'),
    'linux-x86_64': ('uv-x86_64-unknown-linux-gnu.tar.gz', 'c5221ff41b7892bfc223543883600125f6a47fe845093e0f5bdff4f359196d83'),
    'linux-arm64': ('uv-aarch64-unknown-linux-gnu.tar.gz', '71279f8d3c67241e807b9d8db872d1bf541579fb9f08b7d1eb1682196d1e57dc'),
}
UV_URL = 'https://github.com/astral-sh/uv/releases/download/{version}/{asset}'
PYTHON_VERSION = '3.12.16'
MIN_FREE_BYTES = 3 * 1024 ** 3
# What the first install fetches (wheels + Python + uv), shown to the user up front.
DOWNLOAD_MB = {'macos': 330, 'windows': 300, 'linux': 430}
DISK_MB = 1300
UNPACKED_BYTES = 1100 * 1024 ** 2   # the cache fills to about this while uv unpacks the wheels
ENGINE_PACKAGES = ('printpal_cad', 'runner', 'ppcad')
_NO_WINDOW = {'creationflags': 0x08000000} if os.name == 'nt' else {}


class InstallError(Exception):
    pass


def root():
    return paths.engine_root()


def _exe(name):
    return name + '.exe' if os.name == 'nt' else name


def _venv_python(venv):
    return os.path.join(venv, 'Scripts', 'python.exe') if os.name == 'nt' else os.path.join(venv, 'bin', 'python')


def _read(path):
    with open(path, 'rb') as f:
        return f.read()


def engine_version(engine_src):
    text = _read(os.path.join(engine_src, 'printpal_cad', '__init__.py')).decode('utf-8')
    m = re.search(r"^VERSION\s*=\s*'([^']+)'", text, re.M)
    if not m:
        raise InstallError('The plugin bundle is missing its engine version.')
    return m.group(1)


def _tree_hash(*dirs):
    h = hashlib.sha256()
    for top in dirs:
        for base, subdirs, files in os.walk(top):
            subdirs[:] = sorted(d for d in subdirs if d != '__pycache__')
            for name in sorted(files):
                if name.endswith(('.pyc', '.DS_Store')):
                    continue
                p = os.path.join(base, name)
                h.update(os.path.relpath(p, top).replace(os.sep, '/').encode())
                h.update(_read(p))
    return h.hexdigest()[:10]


def lock_hash(engine_src):
    return hashlib.sha256(_read(os.path.join(engine_src, 'requirements.lock'))).hexdigest()[:12]


def _client_dir():
    return os.path.dirname(os.path.abspath(__file__))


def _layout(engine_src):
    version = engine_version(engine_src)
    tag = _tree_hash(*[os.path.join(engine_src, p) for p in ENGINE_PACKAGES], _client_dir())
    r = root()
    return {
        'uv': os.path.join(r, 'uv', UV_VERSION, _exe('uv')),
        'python_dir': os.path.join(r, 'python'),
        'venv': os.path.join(r, 'venvs', lock_hash(engine_src)),
        'engine': os.path.join(r, 'engines', f'{version}-{tag}'),
        'version': version,
    }


def _state():
    try:
        with open(os.path.join(root(), 'state.json'), encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(update):
    data = _state()
    data.update(update)
    paths.ensure_dir(root())
    tmp = os.path.join(root(), f'state.json.{os.getpid()}.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, os.path.join(root(), 'state.json'))


def status(engine_src):
    """{'state': 'ready'|'missing'|'update'|'broken'|'unsupported', 'detail', ...}"""
    tag = paths.platform_tag()
    if tag not in UV_ASSETS:
        return {'state': 'unsupported', 'detail': f'The CAD engine does not support {tag} yet.'}
    try:
        lay = _layout(engine_src)
    except (OSError, InstallError) as e:
        return {'state': 'broken', 'detail': f'The plugin bundle is incomplete ({e}). Reinstall the plugin.'}
    venv_ok = os.path.isfile(os.path.join(lay['venv'], '.printpal-ok'))
    engine_ok = os.path.isfile(os.path.join(lay['engine'], '.printpal-ok'))
    st = _state()
    info = {'download_mb': DOWNLOAD_MB.get(tag.split('-')[0], 400), 'disk_mb': DISK_MB, 'path': root(),
            'version': lay['version']}
    if venv_ok and engine_ok:
        if st.get('selftest', {}).get(lay['engine']) is False:
            return dict(info, state='broken', detail=st.get('selftest_error') or 'The engine failed its self-test.')
        return dict(info, state='ready', detail='Installed')
    if venv_ok or any(os.path.isdir(os.path.join(root(), 'venvs', d)) for d in _listdir(os.path.join(root(), 'venvs'))):
        return dict(info, state='update', detail='An update to the CAD engine is ready to install.',
                    full_download=not venv_ok)
    return dict(info, state='missing', detail='The CAD engine is not installed yet.')


def _listdir(path):
    try:
        return os.listdir(path)
    except OSError:
        return []


def _run(argv, env=None, cancelled=None, on_line=None, timeout=3600):
    """Run a tool, streaming its stderr+stdout lines to on_line. Raises InstallError."""
    full_env = dict(os.environ)
    full_env.update(env or {})
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            env=full_env, text=True, encoding='utf-8', errors='replace', **_NO_WINDOW)
    tail = []
    started = time.time()
    try:
        for line in proc.stdout:
            line = line.rstrip()
            tail = (tail + [line])[-20:]
            if on_line:
                on_line(line)
            if cancelled and cancelled():
                proc.kill()
                raise net.Cancelled()
            if time.time() - started > timeout:
                proc.kill()
                raise InstallError(f'{os.path.basename(argv[0])} took too long.')
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
    if proc.returncode != 0:
        raise InstallError('\n'.join(tail[-8:]) or f'{os.path.basename(argv[0])} failed ({proc.returncode})')


def _uv_env(lay):
    return {'UV_PYTHON_INSTALL_DIR': lay['python_dir'], 'UV_CACHE_DIR': os.path.join(root(), 'cache'),
            'UV_PYTHON_PREFERENCE': 'only-managed', 'UV_NO_CONFIG': '1', 'UV_NO_PROGRESS': '1',
            'NO_COLOR': '1', 'UV_PYTHON_DOWNLOADS': 'automatic'}


def _ensure_uv(lay, report, cancelled):
    if os.path.isfile(lay['uv']):
        return
    asset, sha = UV_ASSETS[paths.platform_tag()]
    tmpdir = tempfile.mkdtemp(prefix='printpal-uv-')
    try:
        archive = os.path.join(tmpdir, asset)
        net.download(UV_URL.format(version=UV_VERSION, asset=asset), archive, cancelled=cancelled,
                     progress=lambda done, total: report(0.05 * (done / total if total else 0.5),
                                                         'Downloading the installer'))
        digest = hashlib.sha256(_read(archive)).hexdigest()
        if digest != sha:
            raise InstallError('The downloaded installer failed its checksum, so it was not used. Try again.')
        want = _exe('uv')
        if asset.endswith('.zip'):
            with zipfile.ZipFile(archive) as z:
                member = next(n for n in z.namelist() if n.rsplit('/', 1)[-1] == want)
                blob = z.read(member)
        else:
            with tarfile.open(archive) as t:
                member = next(m for m in t.getmembers() if m.isfile() and m.name.rsplit('/', 1)[-1] == want)
                blob = t.extractfile(member).read()
        paths.ensure_dir(os.path.dirname(lay['uv']))
        tmp = lay['uv'] + '.part'
        with open(tmp, 'wb') as f:
            f.write(blob)
        os.chmod(tmp, 0o755)
        os.replace(tmp, lay['uv'])
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _ensure_python(lay, report, cancelled):
    report(0.06, 'Installing Python for the CAD engine')
    _run([lay['uv'], 'python', 'install', PYTHON_VERSION], env=_uv_env(lay), cancelled=cancelled)


def _ensure_venv(lay, engine_src, report, cancelled):
    if os.path.isfile(os.path.join(lay['venv'], '.printpal-ok')):
        return
    env = _uv_env(lay)
    shutil.rmtree(lay['venv'], ignore_errors=True)
    report(0.12, 'Creating the engine environment')
    _run([lay['uv'], 'venv', '--python', PYTHON_VERSION, '--no-project', lay['venv']], env=env, cancelled=cancelled)
    lock = os.path.join(engine_src, 'requirements.lock')
    # uv is silent while it downloads, so progress follows the cache filling up.
    stop = threading.Event()

    def watch():
        cache = env['UV_CACHE_DIR']
        while not stop.wait(1.5):
            size = 0
            for base, _dirs, files in os.walk(cache):
                for name in files:
                    try:
                        size += os.lstat(os.path.join(base, name)).st_size
                    except OSError:
                        pass
            frac = min(1.0, size / UNPACKED_BYTES)
            report(0.14 + 0.76 * frac, f'Downloading the CAD libraries ({frac:.0%})')

    threading.Thread(target=watch, daemon=True).start()
    try:
        _run([lay['uv'], 'pip', 'install', '--python', _venv_python(lay['venv']), '--require-hashes', '--no-deps',
              '--color', 'never', '-r', lock], env=env, cancelled=cancelled)
    finally:
        stop.set()
    report(0.91, 'Finishing the engine environment')
    with open(os.path.join(lay['venv'], '.printpal-ok'), 'w') as f:
        f.write(lock_hash(engine_src))
    shutil.rmtree(os.path.join(root(), 'cache'), ignore_errors=True)


def _install_engine(lay, engine_src):
    if os.path.isfile(os.path.join(lay['engine'], '.printpal-ok')):
        return
    parent = paths.ensure_dir(os.path.dirname(lay['engine']))
    tmp = tempfile.mkdtemp(prefix='.install-', dir=parent)
    try:
        ignore = shutil.ignore_patterns('__pycache__', '*.pyc', '.DS_Store', 'tests')
        for name in ENGINE_PACKAGES:
            shutil.copytree(os.path.join(engine_src, name), os.path.join(tmp, name), ignore=ignore)
        shutil.copytree(_client_dir(), os.path.join(tmp, 'printpal_cad_client'), ignore=ignore)
        with open(os.path.join(tmp, '.printpal-ok'), 'w') as f:
            f.write(lay['version'])
        shutil.rmtree(lay['engine'], ignore_errors=True)
        os.replace(tmp, lay['engine'])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def engine_command(engine_src):
    """(argv, cwd, env) that starts the engine's stdio server."""
    lay = _layout(engine_src)
    # Host apps export their own interpreter and library paths; none may leak in.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(('PYTHON', 'VIRTUAL_ENV', 'CONDA', 'DYLD_', 'LD_', 'QT_', 'TCL_', 'TK_'))}
    env.update({'PYTHONPATH': lay['engine'], 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUTF8': '1',
                'PYTHONIOENCODING': 'utf-8', 'PRINTPAL_ENGINE_ROOT': root()})
    return [_venv_python(lay['venv']), '-s', '-m', 'printpal_cad', 'serve'], lay['engine'], env


def selftest(engine_src, timeout=300):
    argv, cwd, env = engine_command(engine_src)
    argv = argv[:-1] + ['selftest']
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, encoding='utf-8',
                              errors='replace', timeout=timeout, **_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'The engine self-test took too long.'}
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith('{'):
            try:
                return json.loads(line)
            except ValueError:
                break
    return {'ok': False, 'error': (proc.stderr or proc.stdout or 'no output')[-800:]}


def install(engine_src, progress=None, cancelled=None):
    """Install or update the engine. progress(fraction_or_None, text). Blocking:
    run it on a worker thread. Raises InstallError, net.NetError or net.Cancelled."""
    def report(frac, text):
        if progress:
            progress(frac, text)

    tag = paths.platform_tag()
    if tag not in UV_ASSETS:
        raise InstallError(f'The CAD engine does not support {tag} yet.')
    paths.ensure_dir(root())
    free = shutil.disk_usage(root()).free
    if free < MIN_FREE_BYTES:
        raise InstallError(f'The CAD engine needs about {DISK_MB // 100 / 10:.1f} GB of free disk space '
                           f'({free / 1024 ** 3:.1f} GB free).')
    try:
        with locks.FileLock(os.path.join(root(), 'install.lock'), timeout=2):
            lay = _layout(engine_src)
            _ensure_uv(lay, report, cancelled)
            _ensure_python(lay, report, cancelled)
            _ensure_venv(lay, engine_src, report, cancelled)
            report(0.93, 'Installing the PrintPal engine')
            _install_engine(lay, engine_src)
            report(0.95, 'Testing the engine')
            result = selftest(engine_src)
            tests = dict(_state().get('selftest') or {})
            tests[lay['engine']] = bool(result.get('ok'))
            _save_state({'selftest': tests, 'selftest_error': None if result.get('ok') else result.get('error'),
                         'installed_at': time.time(), 'uv': UV_VERSION, 'python': PYTHON_VERSION})
            if not result.get('ok'):
                raise InstallError(f"The engine installed but failed its self-test: {result.get('error')}")
            _prune(lay)
            report(1.0, 'Ready')
    except TimeoutError:
        raise InstallError('Another app is installing the CAD engine right now. Wait for it to finish.') from None


def _prune(lay):
    """Remove engine copies and environments no plugin version uses any more
    (keeps the current ones and anything touched in the last 30 days)."""
    cutoff = time.time() - 30 * 86400
    for sub, keep in (('engines', lay['engine']), ('venvs', lay['venv'])):
        top = os.path.join(root(), sub)
        for name in _listdir(top):
            p = os.path.join(top, name)
            if p == keep or name.startswith('.'):
                continue
            try:
                if os.path.getmtime(p) < cutoff:
                    shutil.rmtree(p, ignore_errors=True)
            except OSError:
                pass


def uninstall():
    """Delete the engine (not the sign-in). Returns the bytes freed."""
    freed = 0
    for base, _dirs, files in os.walk(root()):
        for name in files:
            try:
                freed += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    shutil.rmtree(root(), ignore_errors=True)
    return freed
