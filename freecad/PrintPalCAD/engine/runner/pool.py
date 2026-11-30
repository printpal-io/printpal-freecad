# Copied from cad-runner/runner/pool.py by build.py: edit the original.
"""Pool of pre-warmed, single-use worker processes."""
import json
import os
import signal
import subprocess
import sys
import threading
import time

from runner.worker import RESULT_MARK

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# No console window per worker when the parent is a GUI app on Windows.
_POPEN_EXTRA = ({'start_new_session': True} if os.name == 'posix' else
                {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000})


def _container_env():
    return {
        'PATH': os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin'),
        'PYTHONPATH': ROOT,
        'HOME': '/tmp',
        'LANG': 'C.UTF-8',
        'OPENBLAS_NUM_THREADS': '1',
        'OMP_NUM_THREADS': '1',
        'MPLCONFIGDIR': '/tmp/mpl',
    }


def kill_tree(proc):
    try:
        if os.name == 'posix':
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


class WarmPool:
    """`env`, `wrap(kind, argv) -> argv` and `mem_limit_mb` let the desktop
    engine run workers under its own interpreter and OS sandbox; the defaults
    are the cad-runner container's."""

    def __init__(self, kind, size=2, *, python=None, cwd=None, env=None, wrap=None, mem_limit_mb=None):
        self.kind = kind
        self.size = max(0, size)
        self.python = python or sys.executable
        self.cwd = cwd or ROOT
        self.env = env
        self.wrap = wrap
        self.mem_limit_mb = mem_limit_mb
        self._idle = []
        self._lock = threading.Lock()
        self._closed = False
        for _ in range(self.size):
            self._spawn_async()

    def _spawn(self):
        env = dict(self.env) if self.env is not None else _container_env()
        extra = {}
        uid = os.environ.get('CAD_RUNNER_SANDBOX_UID')
        if self.kind == 'cadquery' and uid and hasattr(os, 'geteuid') and os.geteuid() == 0:
            extra = {'user': int(uid), 'group': int(os.environ.get('CAD_RUNNER_SANDBOX_GID', uid)),
                     'extra_groups': []}
        argv = [self.python, '-s', '-m', 'runner.worker', self.kind]
        if self.wrap:
            argv = self.wrap(self.kind, argv)
        proc = subprocess.Popen(argv, cwd=self.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace',
                                **_POPEN_EXTRA, **extra)
        ready = proc.stdout.readline()
        if '@@READY@@' not in ready:
            kill_tree(proc)
            raise RuntimeError(f'{self.kind} worker failed to start: {proc.stderr.read()[-800:]}')
        return proc

    def _spawn_async(self):
        def work():
            try:
                p = self._spawn()
            except Exception:
                return
            with self._lock:
                if self._closed:
                    kill_tree(p)
                else:
                    self._idle.append(p)
        threading.Thread(target=work, daemon=True).start()

    def _take(self):
        with self._lock:
            while self._idle:
                p = self._idle.pop()
                if p.poll() is None:
                    return p
        return self._spawn()

    def _watch(self, proc, stop, tripped):
        try:
            import psutil
            ps = psutil.Process(proc.pid)
        except Exception:
            return
        limit = self.mem_limit_mb << 20
        while not stop.wait(0.1):
            try:
                rss = ps.memory_info().rss + sum(c.memory_info().rss for c in ps.children(recursive=True))
            except Exception:
                return
            if rss > limit:
                tripped.append(rss >> 20)
                kill_tree(proc)
                return

    def run(self, job, timeout, cancelled=None):
        """Run one job. `cancelled()` is polled so the caller can stop it early."""
        proc = self._take()
        if not self._closed:
            self._spawn_async()
        t0 = time.time()
        stop, tripped, aborted = threading.Event(), [], []
        if self.mem_limit_mb:
            threading.Thread(target=self._watch, args=(proc, stop, tripped), daemon=True).start()
        if cancelled:
            def poll():
                while not stop.wait(0.2):
                    if cancelled():
                        aborted.append(True)
                        kill_tree(proc)
                        return
            threading.Thread(target=poll, daemon=True).start()
        try:
            out, err = proc.communicate(json.dumps(job) + '\n', timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            proc.communicate()
            return {'ok': False, 'error': f'timed out after {timeout:.0f} s (simplify the geometry or reduce counts)',
                    'timeout': True, 'secs': round(time.time() - t0, 2)}
        finally:
            stop.set()
        if aborted:
            return {'ok': False, 'error': 'cancelled', 'cancelled': True, 'secs': round(time.time() - t0, 2)}
        if tripped:
            return {'ok': False, 'error': f'stopped: used more than {self.mem_limit_mb} MB of memory '
                                          '(simplify the geometry or reduce counts)',
                    'secs': round(time.time() - t0, 2)}
        lines = [l for l in (out or '').splitlines() if l.startswith(RESULT_MARK)]
        if not lines:
            hint = (err or '').strip().splitlines()[-3:]
            sig = -proc.returncode if proc.returncode and proc.returncode < 0 else None
            reason = f'killed by signal {sig} (memory or CPU limit)' if sig else 'worker exited without a result'
            return {'ok': False, 'error': reason, 'stderr_tail': hint, 'secs': round(time.time() - t0, 2)}
        return json.loads(lines[-1][len(RESULT_MARK):])

    def close(self):
        with self._lock:
            self._closed = True
            for p in self._idle:
                kill_tree(p)
            self._idle.clear()
