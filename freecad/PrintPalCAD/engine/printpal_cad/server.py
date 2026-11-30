"""The engine's stdio server (see printpal_cad_client/engine.py for the protocol).

Ops:
  turn          one agent turn: {session, message, images, model_key, bed_mm}
  run           re-run a program after a parameter change (no model call)
  params        parse a program's parameters
  apply_params  write parameter values into a program
  cancel        stop a running turn or run: {target}
  ping, shutdown
"""
import json
import logging
import os
import sys
import threading
import time
import traceback
import types
import uuid

from printpal_cad_client import auth, net

from . import PROTOCOL, VERSION, agent, images, params
from .backend import PluginBackend
from .local_runner import LocalRunner, RunnerError

log = logging.getLogger('printpal_cad')

STREAM_EVERY_S = 0.25


class Server:
    def __init__(self, out, engine_root, engine_dir, host):
        self.out = out
        self.host = host
        self._write = threading.Lock()
        self._cancels = {}
        self.runner = LocalRunner(engine_root, engine_dir)

    def send(self, obj):
        line = json.dumps(obj, default=str)
        with self._write:
            self.out.write(line + '\n')
            self.out.flush()

    def event(self, rid, event, data):
        self.send({'id': rid, 'event': event, 'data': data})

    # ------------------------------------------------------------------ loop
    def serve(self, stdin):
        self.send({'event': 'ready', 'data': {'version': VERSION, 'protocol': PROTOCOL, 'pid': os.getpid(),
                                              'sandbox': self.runner.sandbox}})
        threading.Thread(target=self.runner.warm_up, daemon=True).start()
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            op, rid, p = msg.get('op'), msg.get('id'), msg.get('params') or {}
            if op == 'shutdown':
                break
            if op == 'cancel':
                ev = self._cancels.get(p.get('target'))
                if ev:
                    ev.set()
                continue
            handler = getattr(self, f'op_{op}', None)
            if handler is None:
                self.event(rid, 'error', {'message': f'unknown op {op}', 'code': 'bad_request'})
                continue
            threading.Thread(target=self._dispatch, args=(handler, rid, p), daemon=True, name=f'op-{op}').start()
        for ev in self._cancels.values():
            ev.set()
        self.runner.close()

    def _dispatch(self, handler, rid, p):
        cancel = threading.Event()
        self._cancels[rid] = cancel
        try:
            self.event(rid, 'result', handler(rid, p, cancel))
        except _UserError as e:
            self.event(rid, 'error', {'message': str(e), 'code': e.code})
        except Exception as e:  # noqa: BLE001
            log.error('op failed:\n%s', traceback.format_exc())
            self.event(rid, 'error', {'message': f'The CAD engine hit an error: {e}'[:400], 'code': 'engine'})
        finally:
            self._cancels.pop(rid, None)

    # ------------------------------------------------------------------ ops
    def op_ping(self, rid, p, cancel):
        return {'version': VERSION, 'protocol': PROTOCOL, 'sandbox': self.runner.sandbox}

    def op_params(self, rid, p, cancel):
        return {'params': params.parse(p.get('code') or '')}

    def op_apply_params(self, rid, p, cancel):
        code = params.apply(p.get('code') or '', p.get('values') or {})
        return {'code': code, 'params': params.parse(code)}

    def op_run(self, rid, p, cancel):
        code = p.get('code') or ''
        sid = _sid(p.get('session_id'))
        job_id = f'{sid}_p{uuid.uuid4().hex[:8]}'
        try:
            res = self.runner.run(job_id, 'cadquery', code, spec=p.get('spec'), previous=p.get('previous'),
                                  cancelled=cancel.is_set)
        except RunnerError as e:
            raise _UserError(str(e), 'engine') from None
        if cancel.is_set():
            raise _UserError('cancelled', 'cancelled')
        if res.get('ok'):
            self.runner.keep(job_id)
        return dict(res, artifacts=self._abs(res.get('artifacts')), params=params.parse(code), code=code)

    def op_turn(self, rid, p, cancel):
        session = p.get('session') or {}
        message = str(p.get('message') or '').strip()
        if not message:
            raise _UserError('Describe what to make or change.', 'bad_request')
        try:
            account = auth.account()
        except auth.AuthError as e:
            raise _UserError(str(e), 'auth') from None
        except net.NetError as e:
            code = {401: 'auth', 403: 'forbidden', 426: 'update'}.get(e.status, 'network')
            raise _UserError(str(e), code) from None
        if not account.get('exempt') and int(account.get('credits') or 0) < int(account.get('min_balance') or 0):
            raise _UserError(f"You need at least {account.get('min_balance')} credits to run the CAD agent "
                             f"(you have {account.get('credits')}).", 'credits')
        models = {m['key']: m for m in account.get('models') or []}
        model_key = p.get('model_key') if p.get('model_key') in models else account.get('default_model_key')
        model = types.SimpleNamespace(key=model_key, vision=bool((models.get(model_key) or {}).get('vision', True)))
        try:
            prepared = [images.prepare(i) for i in (p.get('images') or [])[:4]]
        except images.ImageError as e:
            raise _UserError(str(e), 'bad_image') from None

        sid = _sid(session.get('id'))
        turn_uid = uuid.uuid4().hex
        balance = {'value': account.get('credits'), 'min': int(account.get('min_balance') or 0),
                   'exempt': bool(account.get('exempt'))}

        def on_billing(totals):
            balance['value'] = totals.get('balance')
            self.event(rid, 'progress', {'type': 'billing', **totals})

        backend = PluginBackend(self.runner, model_key=model_key, turn_uid=turn_uid,
                                session_uid=session.get('id') if _is_uuid(session.get('id')) else None,
                                host=self.host, cancel_event=cancel, on_billing=on_billing)
        stream = {'chars': 0, 'reasoning': 0, 'tail': '', 'sent': 0.0}

        def emit(ev):
            kind = ev.get('type')
            if kind in ('token', 'reasoning'):
                if kind == 'token':
                    stream['chars'] += len(ev.get('text') or '')
                    stream['tail'] = (stream['tail'] + (ev.get('text') or ''))[-240:]
                else:
                    stream['reasoning'] += len(ev.get('text') or '')
                now = time.time()
                if now - stream['sent'] >= STREAM_EVERY_S:
                    stream['sent'] = now
                    self.event(rid, 'progress', {'type': 'stream', 'chars': stream['chars'],
                                                 'reasoning_chars': stream['reasoning'], 'tail': stream['tail']})
                return
            if kind == 'reset':
                stream.update(chars=0, reasoning=0, tail='')
            self.event(rid, 'progress', ev)

        ctx = agent.TurnContext(
            job_uid=turn_uid, user_message=message, engine='cadquery', model=model, backend=backend,
            images=prepared, current_code=session.get('code') or '', history=session.get('history') or [],
            previous_spec=session.get('spec') if isinstance(session.get('spec'), dict) else None,
            previous_facts=session.get('facts') if isinstance(session.get('facts'), dict) else None,
            bed_mm=p.get('bed_mm'), artifact_prefix=f'{sid}_{turn_uid[:8]}')
        can_afford = lambda: balance['exempt'] or balance['value'] is None or balance['value'] >= balance['min']  # noqa: E731
        payload = agent.run_turn(ctx, emit, backend.record, can_afford)
        if backend.error_code == 'cancelled' or cancel.is_set():
            raise _UserError('Stopped.', 'cancelled')
        info = payload.get('agent') or {}
        code = payload.get('code') or ''
        return {
            'message': payload.get('message') or '',
            'code': code,
            'agent': info,
            'artifacts': self._abs(info.get('artifacts')) if info.get('passed') is not None else {},
            'params': params.parse(code),
            'images': prepared,
            'billing': dict(backend.totals),
            'error_code': backend.error_code if not code else None,
            'model_key': model_key,
            'turn_uid': turn_uid,
        }

    def _abs(self, artifacts):
        return {k: self.runner.artifact_path(v) for k, v in (artifacts or {}).items() if self.runner.artifact_path(v)}


class _UserError(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def _sid(value):
    s = ''.join(ch for ch in str(value or '') if ch.isalnum())[:12]
    return s or 'session'


def _is_uuid(value):
    try:
        return str(uuid.UUID(str(value))) == str(value)
    except (ValueError, TypeError):
        return False


def main(engine_root, host):
    # The protocol owns the original stdout; anything else printed (by us or
    # a library, from Python or C) goes to stderr, which is the log file.
    proto = os.fdopen(os.dup(1), 'w', encoding='utf-8', buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    engine_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    server = Server(proto, engine_root, engine_dir, host)
    log.info('engine %s starting for %s (sandbox: %s)', VERSION, host, server.runner.sandbox)
    server.serve(sys.stdin)
