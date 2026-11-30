"""Runs the agent's programs on this computer: the desktop twin of the
cad-runner service (cad-runner/runner/server.py handle_run).

A program executes in a single-use worker (runner/worker.py) inside the
in-process sandbox and the OS boundary from oslimits.py, writing only to a
private scratch folder. This (trusted) process copies the outputs into the
job's artifact folder, then a second sandboxed worker measures and renders
them.
"""
import os
import re
import shutil
import sys
import tempfile
import threading
import time

from runner.pool import WarmPool

from . import oslimits

JOB_ID_RX = re.compile(r'^[A-Za-z0-9_-]{1,96}$')
MAX_CODE_BYTES = 400_000
OUTPUTS = ('out.stl', 'out.step', 'out.3mf')
ARTIFACT_TTL_S = 7 * 86400
KEPT_TTL_S = 45 * 86400
# Raw OpenCascade can write files from C++, past the confinement of
# CadQuery's own file functions; programs get by with cq, math and numpy.
DENY_IMPORTS = ('OCP',)


class RunnerError(RuntimeError):
    pass


def _ensure(path):
    os.makedirs(path, exist_ok=True)
    return path


class LocalRunner:
    def __init__(self, engine_root, engine_dir, max_jobs=2, warm=1, mem_limit_mb=3072):
        self.engine_root = os.path.realpath(engine_root)
        self.engine_dir = os.path.realpath(engine_dir)
        jobs = _ensure(os.path.join(self.engine_root, 'jobs'))
        self.scratch = os.path.realpath(_ensure(os.path.join(jobs, 'scratch')))
        self.artifacts = os.path.realpath(_ensure(os.path.join(jobs, 'artifacts')))
        self.tmp = _ensure(os.path.join(self.scratch, 'tmp'))
        self.mpl = _ensure(os.path.join(self.scratch, 'mpl'))
        self.slots = threading.BoundedSemaphore(max_jobs)
        self.warm = warm
        self.mem_limit_mb = mem_limit_mb
        self.sandbox = oslimits.wrapper([], [])[1]
        self._pools = {}
        self._lock = threading.Lock()
        if os.name == 'nt':
            for d in (self.scratch, self.artifacts):
                oslimits.label_low_integrity(d)
        self.janitor()

    # ------------------------------------------------------------------ workers
    def _env(self):
        env = {'PYTHONPATH': self.engine_dir, 'HOME': self.scratch, 'TMPDIR': self.tmp, 'TEMP': self.tmp,
               'TMP': self.tmp, 'LANG': 'C.UTF-8', 'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1',
               'MPLCONFIGDIR': self.mpl, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUTF8': '1'}
        if os.name == 'nt':
            for key in ('SYSTEMROOT', 'WINDIR', 'PATH', 'PATHEXT', 'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE'):
                if os.environ.get(key):
                    env[key] = os.environ[key]
        else:
            env['PATH'] = '/usr/bin:/bin'
        return env

    def _pool(self, kind):
        with self._lock:
            if kind in self._pools:
                return self._pools[kind]
            read = [self.engine_root, self.engine_dir, sys.prefix, sys.base_prefix,
                    os.path.dirname(os.path.realpath(sys.executable))]
            write = [self.scratch] if kind == 'cadquery' else [self.scratch, self.artifacts]
            wrap, level = oslimits.wrapper(read, write)
            self.sandbox = level
            pool = WarmPool(kind, size=self.warm, python=sys.executable, cwd=self.engine_dir, env=self._env(),
                            wrap=wrap, mem_limit_mb=self.mem_limit_mb)
            self._pools[kind] = pool
            return pool

    def warm_up(self):
        self._pool('cadquery')
        self._pool('check')

    def close(self):
        with self._lock:
            pools, self._pools = list(self._pools.values()), {}
        for p in pools:
            p.close()

    # ------------------------------------------------------------------ jobs
    def run(self, job_id, engine, code, spec=None, previous=None, outputs=('stl', 'step', '3mf'), render=True,
            timeout_s=90, cancelled=None):
        if not JOB_ID_RX.match(job_id or ''):
            raise RunnerError('bad job id')
        if engine != 'cadquery':
            raise RunnerError('The desktop engine runs CadQuery programs only.')
        if not (code or '').strip() or len(code.encode()) > MAX_CODE_BYTES:
            raise RunnerError('The program is empty or too large.')
        outputs = [o for o in outputs if o in ('stl', 'step', '3mf')]
        timeout = float(min(max(float(timeout_s or 90), 5), 240))
        workdir = os.path.join(self.artifacts, job_id)
        shutil.rmtree(workdir, ignore_errors=True)
        os.makedirs(workdir)
        with open(os.path.join(workdir, 'model.py'), 'w', encoding='utf-8') as f:
            f.write(code)
        t0 = time.time()
        with self.slots:
            scratch = tempfile.mkdtemp(prefix='job-', dir=self.scratch)
            try:
                shutil.copy(os.path.join(workdir, 'model.py'), scratch)
                ex = self._pool('cadquery').run(
                    {'workdir': scratch, 'outputs': outputs, 'cpu_s': int(timeout) + 5, 'mem_mb': self.mem_limit_mb,
                     'read_prefixes': [self.engine_dir], 'deny_imports': list(DENY_IMPORTS),
                     'confine_files': True, 'low_integrity': True},
                    timeout=timeout + 20, cancelled=cancelled)
                for name in OUTPUTS:
                    p = os.path.join(scratch, name)
                    if os.path.isfile(p) and not os.path.islink(p):
                        shutil.copyfile(p, os.path.join(workdir, name))
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
            stl = os.path.join(workdir, 'out.stl')
            checks = None
            if ex.get('ok') and os.path.exists(stl):
                png = os.path.join(workdir, 'views.png') if render else None
                checks = self._pool('check').run({'stl': stl, 'spec': spec, 'previous': previous, 'png': png},
                                                 timeout=150, cancelled=cancelled)
                if checks and not checks.get('facts'):
                    ex = dict(ex, ok=False, error=checks.get('error') or 'the model could not be measured')
            elif ex.get('ok'):
                ex = dict(ex, ok=False, error='no geometry was exported')
        artifacts = {k: f'{job_id}/{n}' for k, n in (('stl', 'out.stl'), ('step', 'out.step'), ('3mf', 'out.3mf'),
                                                      ('png', 'views.png'))
                     if os.path.exists(os.path.join(workdir, n))}
        return {'ok': bool(ex.get('ok') and checks and 'facts' in checks), 'engine': engine, 'exec': ex,
                'checks': checks, 'artifacts': artifacts, 'secs': round(time.time() - t0, 2)}

    def artifact_path(self, rel):
        if not rel:
            return None
        p = os.path.realpath(os.path.join(self.artifacts, rel))
        if not p.startswith(self.artifacts + os.sep) or not os.path.isfile(p):
            return None
        return p

    def keep(self, job_id):
        d = os.path.join(self.artifacts, job_id)
        if JOB_ID_RX.match(job_id or '') and os.path.isdir(d):
            open(os.path.join(d, '.keep'), 'w').close()

    def janitor(self):
        now = time.time()
        for top, ttl in ((self.artifacts, None), (self.scratch, 86400)):
            try:
                names = os.listdir(top)
            except OSError:
                continue
            for name in names:
                p = os.path.join(top, name)
                if top == self.scratch and name in ('tmp', 'mpl'):
                    continue
                try:
                    age = now - os.path.getmtime(p)
                    limit = ttl or (KEPT_TTL_S if os.path.exists(os.path.join(p, '.keep')) else ARTIFACT_TTL_S)
                    if os.path.isdir(p) and age > limit:
                        shutil.rmtree(p, ignore_errors=True)
                except OSError:
                    pass
