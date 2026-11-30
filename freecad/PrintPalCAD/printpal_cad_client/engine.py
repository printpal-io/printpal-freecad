"""The engine process, seen from a CAD app.

One JSON object per line in each direction over stdin/stdout. Requests carry
an id; the engine answers with any number of `progress` events and one final
`result` or `error` for that id. Callbacks run on the reader thread: hosts
hand them to their UI thread (Blender timers, Fusion custom events, Qt).
"""
import json
import os
import subprocess
import threading
import time
import uuid

from . import paths, runtime

_NO_WINDOW = {'creationflags': 0x08000000} if os.name == 'nt' else {}


class EngineError(Exception):
    pass


class Engine:
    def __init__(self, engine_src, host, host_version='', plugin_version='', log=None):
        self.engine_src = engine_src
        self.host = host
        self.host_version = host_version
        self.plugin_version = plugin_version
        self.log = log or (lambda msg: None)
        self._proc = None
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._handlers = {}
        self._ready = threading.Event()
        self.info = {}

    # ------------------------------------------------------------------ lifecycle
    @property
    def alive(self):
        return self._proc is not None and self._proc.poll() is None

    def start(self, timeout=90):
        with self._lock:
            if self.alive:
                return
            argv, cwd, env = runtime.engine_command(self.engine_src)
            env.update({'PRINTPAL_HOST': self.host, 'PRINTPAL_HOST_VERSION': self.host_version,
                        'PRINTPAL_PLUGIN_VERSION': self.plugin_version})
            log_dir = paths.ensure_dir(os.path.join(runtime.root(), 'logs'))
            self._stderr = open(os.path.join(log_dir, f'engine-{self.host}.log'), 'a', encoding='utf-8')
            self._ready.clear()
            self._proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=self._stderr, text=True, encoding='utf-8', errors='replace',
                                          bufsize=1, **_NO_WINDOW)
            threading.Thread(target=self._read, args=(self._proc,), daemon=True, name='printpal-engine').start()
        if not self._ready.wait(timeout):
            self.stop()
            raise EngineError('The CAD engine did not start. Reinstall it from the plugin settings.')

    def stop(self):
        with self._lock:
            proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            with self._write_lock:
                proc.stdin.write(json.dumps({'op': 'shutdown'}) + '\n')
                proc.stdin.flush()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            proc.kill()
        self._fail_all('The CAD engine stopped.')

    # ------------------------------------------------------------------ requests
    def request(self, op, params=None, on_event=None):
        """Send a request; on_event(event, data) receives its progress and its
        final 'result' or 'error'. Returns the request id."""
        if not self.alive:
            self.start()
        rid = uuid.uuid4().hex[:12]
        self._handlers[rid] = on_event or (lambda event, data: None)
        self._send({'id': rid, 'op': op, 'params': params or {}})
        return rid

    def call(self, op, params=None, timeout=120):
        """Blocking request for quick operations (params, ping)."""
        box, done = {}, threading.Event()

        def on_event(event, data):
            if event in ('result', 'error'):
                box.update(event=event, data=data)
                done.set()

        self.request(op, params, on_event)
        if not done.wait(timeout):
            raise EngineError(f'The CAD engine did not answer ({op}).')
        if box['event'] == 'error':
            raise EngineError(box['data'].get('message') or 'engine error')
        return box['data']

    def cancel(self, rid):
        if self.alive and rid:
            self._send({'id': uuid.uuid4().hex[:12], 'op': 'cancel', 'params': {'target': rid}})

    def busy(self):
        return bool(self._handlers)

    def _send(self, obj):
        with self._write_lock:
            try:
                self._proc.stdin.write(json.dumps(obj) + '\n')
                self._proc.stdin.flush()
            except (OSError, AttributeError, ValueError) as e:
                raise EngineError(f'The CAD engine is not running ({e}).') from None

    # ------------------------------------------------------------------ reader
    def _read(self, proc):
        for line in proc.stdout:
            line = line.strip()
            if not line.startswith('{'):
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            event, rid, data = msg.get('event'), msg.get('id'), msg.get('data') or {}
            if event == 'ready':
                self.info = data
                self._ready.set()
                continue
            handler = self._handlers.get(rid)
            if handler is None:
                continue
            if event in ('result', 'error'):
                self._handlers.pop(rid, None)
            try:
                handler(event, data)
            except Exception as e:  # noqa: BLE001
                self.log(f'engine event handler failed: {e}')
        code = proc.wait()
        if code not in (0, None) and self._proc is proc:
            self.log(f'CAD engine exited with code {code}')
        self._fail_all('The CAD engine stopped unexpectedly. Try again; if it keeps happening, reinstall '
                       'the engine from the plugin settings.' if code else 'The CAD engine stopped.')

    def _fail_all(self, message):
        handlers, self._handlers = self._handlers, {}
        for handler in handlers.values():
            try:
                handler('error', {'message': message, 'code': 'engine'})
            except Exception:  # noqa: BLE001
                pass


def wait_ready(engine, timeout=60):
    """Start the engine and return its 'ready' info (version, protocol)."""
    t0 = time.time()
    engine.start(timeout=timeout)
    return dict(engine.info, startup_s=round(time.time() - t0, 1))
