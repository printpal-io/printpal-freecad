# Copied from cad-runner/runner/sandbox.py by build.py: edit the original.
"""In-process restrictions for executing model-written CadQuery programs.

The outer boundary does the heavy lifting: the cad-runner container (no
network, no secrets, read-only root, non-root user, cgroup limits) or, in the
desktop plugins' local engine, a macOS Seatbelt profile. This adds rlimits and
a PEP 578 audit hook so a program cannot open sockets, spawn processes, load
native code, import modules outside the allowlist, or touch files outside its
job directory. The hook can not be removed once installed.
"""
import os
import sys

try:
    import resource
except ImportError:  # Windows
    resource = None

ALLOWED_IMPORT_ROOTS = frozenset({
    'cadquery', 'OCP', 'ppcad', 'numpy', 'math', 'cmath', 'random', 'itertools', 'functools',
    'collections', 'dataclasses', 'typing', 'typing_extensions', 're', 'json', 'enum', 'copy',
    'string', 'fractions', 'decimal', 'statistics', 'operator', 'abc', 'numbers', 'textwrap',
    'warnings', 'contextlib', 'bisect', 'heapq', 'array', 'struct', 'time', 'datetime',
})

BLOCKED_EVENTS = frozenset({
    'socket.__new__', 'socket.bind', 'socket.connect', 'socket.getaddrinfo', 'socket.sendto',
    'subprocess.Popen', 'os.system', 'os.exec', 'os.posix_spawn', 'os.spawn', 'os.fork',
    'os.forkpty', 'os.kill', 'os.killpg', 'ctypes.dlopen', 'ctypes.dlsym', 'ctypes.cdata',
    'ctypes.addressof', 'ctypes.string_at', 'ctypes.wstring_at', 'ctypes.call_function',
    'urllib.Request', 'webbrowser.open', 'sys.addaudithook', 'sys.setprofile', 'sys.settrace',
    'cpython.run_command', 'cpython.run_module', 'cpython.run_file', 'os.putenv', 'os.unsetenv',
    'os.chmod', 'os.chown', 'os.link', 'os.symlink', 'os.truncate', 'os.utime', 'os.setxattr',
})

PATH_EVENTS = frozenset({'os.remove', 'os.rename', 'os.rmdir', 'os.mkdir', 'shutil.rmtree',
                         'shutil.copyfile', 'shutil.move', 'os.scandir', 'os.listdir'})


def apply_limits(cpu_s=60, mem_mb=4096, fsize_mb=256, nofile=256):
    if resource is None:
        return  # the parent's wall-clock timeout and memory watchdog still apply
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s + 5))
    resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_mb << 20, fsize_mb << 20))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (nofile, nofile))
    except (ValueError, OSError):
        pass
    try:
        resource.setrlimit(resource.RLIMIT_AS, (mem_mb << 20, mem_mb << 20))
    except (ValueError, OSError):
        pass  # macOS dev hosts do not enforce RLIMIT_AS; the container cgroup still does


def program_builtins(allowed=ALLOWED_IMPORT_ROOTS):
    """Builtins for model code: same as normal, but every `import` the program
    itself writes must be on the allowlist, even if the module is already
    loaded (CPython only audits imports of modules that are not cached)."""
    import builtins
    real_import = builtins.__import__

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level or name.split('.')[0] not in allowed:
            raise ImportError(f"import of '{name}' is not allowed in CAD programs")
        return real_import(name, globals, locals, fromlist, level)

    b = dict(vars(builtins))
    b['__import__'] = guarded_import
    for name in ('breakpoint', 'input', 'help', 'exit', 'quit'):
        b.pop(name, None)
    return b


def _norm(p):
    try:
        return os.path.normcase(os.path.realpath(os.fsdecode(p)))
    except Exception:
        return None


def install(workdir, read_prefixes=(), allowed=ALLOWED_IMPORT_ROOTS):
    """Lock the current process down. Call after every library the program
    needs has been imported and right before exec'ing model code."""
    workdir = _norm(workdir)
    readable = tuple(_norm(p) for p in read_prefixes if p) + (workdir,)

    def inside(path, roots):
        return path is not None and any(path == r or path.startswith(r.rstrip(os.sep) + os.sep) for r in roots)

    def hook(event, args):
        if event == 'import':
            name = args[0] or ''
            if name.split('.')[0] not in allowed and name not in sys.modules:
                raise ImportError(f"import of '{name}' is not allowed in CAD programs")
            return
        if event in BLOCKED_EVENTS or event.startswith(('socket.', 'ctypes.', 'subprocess.')):
            raise PermissionError(f"'{event}' is not allowed in CAD programs")
        if event == 'open':
            path, mode = args[0], args[1] if len(args) > 1 else 'r'
            if isinstance(path, int):
                return
            p = _norm(path)
            flags = args[2] if len(args) > 2 else 0
            writing = (isinstance(mode, str) and any(c in mode for c in 'wax+')) or \
                (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND))
            if writing and not inside(p, (workdir,)):
                raise PermissionError(f'writing {path!r} is not allowed')
            if not writing and not inside(p, readable):
                raise PermissionError(f'reading {path!r} is not allowed')
            return
        if event in PATH_EVENTS:
            for a in args:
                if isinstance(a, (str, bytes, os.PathLike)) and not inside(_norm(a), (workdir,)):
                    raise PermissionError(f"'{event}' outside the job directory is not allowed")

    os.environ.clear()
    os.chdir(workdir)
    sys.addaudithook(hook)
