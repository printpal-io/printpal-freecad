"""OS-level boundaries for the worker processes that run model-written code.

macOS: a Seatbelt profile (sandbox-exec). No network, no new processes, writes
only in the engine's scratch folders, and nothing in the home folder readable
except the engine's own files.
Linux: bubblewrap when installed (read-only system, no network, writable
scratch). Windows: the worker lowers its own integrity level (runner/worker.py),
so Windows refuses writes to the user's files; the scratch folder is labelled
low integrity here so outputs can still be written.
Each returns None when unavailable; the in-process sandbox still applies.
"""
import os
import shutil
import subprocess
import sys


def _q(path):
    return '"' + path.replace('\\', '\\\\').replace('"', '\\"') + '"'


def seatbelt_profile(read_dirs, write_dirs, exec_paths):
    home = os.path.realpath(os.path.expanduser('~'))
    subpaths = lambda dirs: ' '.join(f'(subpath {_q(os.path.realpath(d))})' for d in dirs)  # noqa: E731
    return '\n'.join([
        '(version 1)',
        '(allow default)',
        '(deny network*)',
        '(deny process-fork)',
        '(deny process-exec*)',
        '(allow process-exec* ' + ' '.join(f'(literal {_q(p)})' for p in exec_paths) + ')',
        '(deny file-write*)',
        '(allow file-write* ' + subpaths(write_dirs) +
        ' (literal "/dev/null") (literal "/dev/zero") (literal "/dev/dtracehelper") (regex #"^/dev/tty"))',
        f'(deny file-read* (subpath {_q(home)}) (subpath "/Volumes") (subpath "/Network"))',
        '(allow file-read* ' + subpaths(read_dirs) + ')',
    ])


def wrapper(read_dirs, write_dirs):
    """A function (kind, argv) -> argv that runs a worker inside the OS
    boundary, and its name; (None, 'basic') when there is none here."""
    if sys.platform == 'darwin' and os.path.exists('/usr/bin/sandbox-exec'):
        python = sys.executable
        execs = sorted({python, os.path.realpath(python)})
        profile = seatbelt_profile(read_dirs, write_dirs, execs)
        return (lambda kind, argv: ['/usr/bin/sandbox-exec', '-p', profile] + argv), 'seatbelt'
    if sys.platform.startswith('linux'):
        bwrap = shutil.which('bwrap')
        if bwrap and _bwrap_works(bwrap):
            def wrap(kind, argv):
                args = [bwrap, '--die-with-parent', '--unshare-all', '--new-session', '--ro-bind', '/', '/',
                        '--dev', '/dev', '--proc', '/proc', '--tmpfs', os.path.expanduser('~')]
                for d in read_dirs:
                    args += ['--ro-bind', d, d]
                for d in write_dirs:
                    args += ['--bind', d, d]
                return args + ['--'] + argv
            return wrap, 'bubblewrap'
    if os.name == 'nt':
        return None, 'low-integrity'
    return None, 'basic'


def _bwrap_works(bwrap):
    try:
        return subprocess.run([bwrap, '--ro-bind', '/', '/', '--unshare-net', '/bin/true'],
                              capture_output=True, timeout=10).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def label_low_integrity(path):
    """Let a low-integrity worker write in *path* (Windows only)."""
    if os.name != 'nt':
        return True
    try:
        res = subprocess.run(['icacls', path, '/setintegritylevel', '(OI)(CI)low'], capture_output=True,
                             timeout=30, creationflags=0x08000000)
        return res.returncode == 0
    except Exception:  # noqa: BLE001
        return False
