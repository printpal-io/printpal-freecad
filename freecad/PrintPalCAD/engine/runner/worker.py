# Copied from cad-runner/runner/worker.py by build.py: edit the original.
"""Single-use worker process: `python -m runner.worker cadquery|check`.

Imports its heavy libraries while idle, reads ONE job (a JSON line) from stdin,
writes ONE result line prefixed with RESULT_MARK to stdout, then exits. The
pool keeps a few of these warm so a job doesn't pay the import cost.
"""
import io
import json
import os
import sys
import time
import traceback

RESULT_MARK = '@@RESULT@@'

if sys.platform == 'darwin':
    FONT_DIRS = ['/System/Library/Fonts', '/Library/Fonts']
elif os.name == 'nt':
    FONT_DIRS = [os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'Fonts')]
else:
    FONT_DIRS = ['/usr/share/fonts', '/usr/local/share/fonts', '/etc/fonts']


def _emit(obj):
    sys.__stdout__.write(RESULT_MARK + json.dumps(obj) + '\n')
    sys.__stdout__.flush()


def _warm_cadquery():
    import tempfile
    import cadquery as cq
    import ppcad  # noqa: F401  (helpers the programs may use)
    import numpy  # noqa: F401
    with tempfile.TemporaryDirectory() as d:
        box = cq.Workplane('XY').box(2, 2, 2)
        cq.exporters.export(box, os.path.join(d, 'w.stl'))
        cq.exporters.export(box, os.path.join(d, 'w.step'))
        cq.exporters.export(box, os.path.join(d, 'w.3mf'))
    return cq


def _as_parts(result, cq):
    """Normalise `result` into [(name, cq.Shape)]: Workplane, Shape, Assembly,
    or a list / dict of those."""
    if isinstance(result, dict):
        items = list(result.items())
    elif isinstance(result, (list, tuple)):
        items = [(f'part_{i + 1}', r) for i, r in enumerate(result)]
    else:
        items = [('part_1', result)]
    parts = []
    for name, obj in items:
        if isinstance(obj, cq.Assembly):
            obj = obj.toCompound()
        if isinstance(obj, cq.Workplane):
            vals = [v for v in obj.vals() if isinstance(v, cq.Shape)]
            if not vals:
                raise TypeError(f"'{name}' is a Workplane with no solids")
            obj = vals[0] if len(vals) == 1 else cq.Compound.makeCompound(vals)
        if not isinstance(obj, cq.Shape):
            raise TypeError(f"result '{name}' is {type(obj).__name__}, expected a CadQuery solid")
        parts.append((str(name), obj))
    return parts


def _confine_file_apis(cq, workdir):
    """CadQuery reads and writes files in C++, where the audit hook can't see
    it: its import/export entry points only accept paths in the job directory.
    (The OS boundary around the worker is what holds for raw OCP calls.)"""
    import functools
    import re
    import types
    root = os.path.normcase(os.path.realpath(workdir))
    name_rx = re.compile(r'^(export|import|save|write|read)', re.I)

    def check(value):
        if isinstance(value, (str, bytes, os.PathLike)):
            p = os.path.normcase(os.path.realpath(os.fsdecode(value)))
            if p != root and not p.startswith(root.rstrip(os.sep) + os.sep):
                raise PermissionError(f'{os.fsdecode(value)!r} is outside the job directory')

    def guard(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            for v in list(args) + list(kwargs.values()):
                check(v)
            return fn(*args, **kwargs)
        return inner

    for mod_name, mod in list(sys.modules.items()):
        if mod is None or not mod_name.startswith(('cadquery.occ_impl.exporters', 'cadquery.occ_impl.importers')):
            continue
        for attr, fn in list(vars(mod).items()):
            if isinstance(fn, types.FunctionType) and name_rx.match(attr) and \
                    getattr(fn, '__module__', '').startswith('cadquery'):
                setattr(mod, attr, guard(fn))
    for cls in (cq.Shape, cq.Assembly, cq.Sketch, cq.Workplane):
        for attr, fn in list(vars(cls).items()):
            if not name_rx.match(attr):
                continue
            if isinstance(fn, (classmethod, staticmethod)) and isinstance(fn.__func__, types.FunctionType):
                setattr(cls, attr, type(fn)(guard(fn.__func__)))
            elif isinstance(fn, types.FunctionType):
                setattr(cls, attr, guard(fn))


def _lower_integrity():
    """Windows: drop this process to low integrity before model code runs,
    so Windows refuses writes outside low-labelled folders (the job dir)."""
    import ctypes
    from ctypes import wintypes
    advapi, kernel = ctypes.WinDLL('advapi32', use_last_error=True), ctypes.WinDLL('kernel32', use_last_error=True)
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008 | 0x0080, ctypes.byref(token)):
        raise OSError(ctypes.get_last_error(), 'OpenProcessToken')
    sid = ctypes.c_void_p()
    if not advapi.ConvertStringSidToSidW('S-1-16-4096', ctypes.byref(sid)):
        raise OSError(ctypes.get_last_error(), 'ConvertStringSidToSid')

    class SidAndAttributes(ctypes.Structure):
        _fields_ = [('Sid', ctypes.c_void_p), ('Attributes', wintypes.DWORD)]

    label = SidAndAttributes(sid, 0x20)  # SE_GROUP_INTEGRITY
    size = ctypes.sizeof(label) + advapi.GetLengthSid(sid)
    if not advapi.SetTokenInformation(token, 25, ctypes.byref(label), size):  # TokenIntegrityLevel
        raise OSError(ctypes.get_last_error(), 'SetTokenInformation')
    kernel.LocalFree(sid)
    kernel.CloseHandle(token)


def run_cadquery(job, cq):
    from runner import sandbox
    workdir = job['workdir']
    code = open(os.path.join(workdir, 'model.py')).read()
    out = {'ok': False}
    read_prefixes = [os.path.dirname(os.path.dirname(cq.__file__)), sys.prefix, sys.base_prefix, '/usr/lib',
                     os.path.dirname(os.path.dirname(__file__))] + FONT_DIRS + list(job.get('read_prefixes') or [])
    allowed = sandbox.ALLOWED_IMPORT_ROOTS - frozenset(job.get('deny_imports') or ())
    sandbox.apply_limits(cpu_s=int(job.get('cpu_s', 90)), mem_mb=int(job.get('mem_mb', 4096)))
    if job.get('confine_files'):
        _confine_file_apis(cq, workdir)
    if job.get('low_integrity') and os.name == 'nt':
        try:
            _lower_integrity()
            out['low_integrity'] = True
        except OSError as e:
            out['low_integrity_error'] = str(e)[:200]
    sandbox.install(workdir, read_prefixes, allowed)
    buf = io.StringIO()
    t0 = time.time()
    try:
        import math
        import ppcad
        ns = {'__name__': '__cad__', '__builtins__': sandbox.program_builtins(allowed), 'cq': cq, 'math': math,
              'ppcad': ppcad}
        stdout = sys.stdout
        sys.stdout = buf
        try:
            exec(compile(code, 'model.py', 'exec'), ns)
        finally:
            sys.stdout = stdout
        if 'result' not in ns:
            raise NameError('the program must assign the final geometry to `result`')
        parts = _as_parts(ns['result'], cq)
        shape = parts[0][1] if len(parts) == 1 else cq.Compound.makeCompound([p for _, p in parts])
        out['exec_secs'] = round(time.time() - t0, 2)
        out['brep_valid'] = bool(shape.isValid())
        out['solids'] = len(shape.Solids())
        out['part_names'] = [n for n, _ in parts]
        tol = float(job.get('stl_tolerance', 0.01))
        cq.exporters.export(shape, 'out.stl', tolerance=tol, angularTolerance=0.15)
        if 'step' in job.get('outputs', ()):
            cq.exporters.export(shape, 'out.step')
        if '3mf' in job.get('outputs', ()):
            cq.exporters.export(shape, 'out.3mf', tolerance=tol, angularTolerance=0.15)
        out['ok'] = True
    except BaseException as e:  # SystemExit from model code is a failure too
        tb = traceback.extract_tb(e.__traceback__)
        frames = [f'line {f.lineno}: {f.line}' for f in tb if f.filename == 'model.py']
        out['error'] = f'{type(e).__name__}: {e}'[:800]
        out['trace'] = frames[-4:]
    out['stdout_tail'] = buf.getvalue()[-1500:]
    out['secs'] = round(time.time() - t0, 2)
    return out


def run_check(job):
    from runner import checks, render, sandbox
    sandbox.apply_limits(cpu_s=int(job.get('cpu_s', 120)), mem_mb=int(job.get('mem_mb', 4096)))
    t0 = time.time()
    res = checks.evaluate(job['stl'], job.get('spec'), previous=job.get('previous'))
    if job.get('png'):
        try:
            render.render_sheet(job['stl'], job['png'])
            res['png'] = job['png']
        except Exception as e:
            res['render_error'] = str(e)[:300]
    res['secs'] = round(time.time() - t0, 2)
    return res


def main():
    kind = sys.argv[1]
    os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
    if kind == 'cadquery':
        cq = _warm_cadquery()
    else:
        from runner import checks, render  # noqa: F401
        import matplotlib  # noqa: F401
    sys.__stdout__.write('@@READY@@\n')
    sys.__stdout__.flush()
    line = sys.stdin.readline()
    if not line:
        return
    job = json.loads(line)
    try:
        result = run_cadquery(job, cq) if kind == 'cadquery' else run_check(job)
    except BaseException as e:
        result = {'ok': False, 'error': f'worker crashed: {type(e).__name__}: {e}'[:500]}
    _emit(result)
    os._exit(0)


if __name__ == '__main__':
    main()
