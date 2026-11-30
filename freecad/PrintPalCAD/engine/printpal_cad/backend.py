"""agent.run_turn backend for the desktop engine: model calls through
printpal.io (billed to the signed-in account), programs on this computer."""
import time
import urllib.parse

from printpal_cad_client import auth, net, paths

from . import VERSION, PROTOCOL
from .agent import LLMError, RunnerError
from .local_runner import RunnerError as LocalRunnerError

API = '/api/ai-cad/plugin/v1'

# What the UI should offer for a failed call.
CODES = {401: 'auth', 402: 'credits', 403: 'forbidden', 413: 'too_large', 426: 'update', 429: 'rate'}


class ModelError(LLMError):
    def __init__(self, message, code='model'):
        super().__init__(message)
        self.code = code


class PluginBackend:
    def __init__(self, runner, *, model_key, turn_uid, session_uid, host, cancel_event, on_billing=None):
        self.runner = runner
        self.model_key = model_key
        self.turn_uid = turn_uid
        self.session_uid = session_uid
        self.host = host
        self.cancel = cancel_event
        self.on_billing = on_billing or (lambda billing: None)
        self.base = paths.base_url()
        self.design_calls = 0
        self.error_code = None
        self.totals = {'credits_charged': 0, 'cost_usd': 0.0, 'balance': None, 'calls': 0}

    def _fail(self, message, code):
        self.error_code = code
        raise ModelError(message, code)

    # ------------------------------------------------------------------ model
    def complete(self, purpose, messages, *, engine, request_text, emit=None, effort=None, max_out=None,
                 tools=False, json_mode=False):
        if self.cancel.is_set():
            self._fail('cancelled', 'cancelled')
        phase = 'review' if purpose == 'review' else ('generate' if self.design_calls == 0 else 'repair')
        if purpose == 'design':
            self.design_calls += 1
        body = {'protocol': PROTOCOL, 'purpose': purpose, 'engine': engine, 'model_key': self.model_key,
                'messages': messages, 'request_text': request_text, 'effort': effort, 'max_tokens': max_out,
                'tools': bool(tools), 'json_mode': bool(json_mode), 'turn_uid': self.turn_uid,
                'session_uid': self.session_uid, 'phase': phase,
                'client': {'host': self.host, 'engine_version': VERSION}}
        box = {}

        def on_event(ev):
            kind = ev.get('type')
            if kind in ('reasoning', 'token'):
                box['streamed'] = True
                if emit:
                    emit(ev)
            elif kind in ('done', 'error'):
                box['final'] = ev

        t0 = time.time()
        refresh, refreshed = False, False
        for attempt in range(3):
            try:
                headers = auth.auth_headers(self.base, force_refresh=refresh)
            except auth.AuthError as e:
                self._fail(str(e), 'auth')
            except net.NetError as e:
                self._fail(str(e), 'network')
            refresh = False
            try:
                net.stream_events(f'{self.base}{API}/complete', body, headers=headers, on_event=on_event,
                                  cancelled=self.cancel.is_set, timeout=90)
                break
            except net.Cancelled:
                self._fail('cancelled', 'cancelled')
            except net.NetError as e:
                if 'final' in box:
                    break
                if e.status == 401 and not refreshed and (auth.current(self.base) or {}).get('kind') == 'oauth':
                    refresh = refreshed = True
                    continue
                if e.status:
                    self._fail(str(e), CODES.get(e.status, 'server'))
                # Only retry before anything streamed: a call that already ran was billed.
                if attempt < 2 and not box.get('streamed'):
                    time.sleep(2 * (attempt + 1))
                    continue
                self._fail(str(e), 'network')
        final = box.get('final')
        if not final:
            self._fail('The connection to PrintPal ended before the model finished. Try again.', 'network')
        billing = final.get('billing') or {}
        if billing:
            self.totals['credits_charged'] += int(billing.get('credits_charged') or 0)
            self.totals['cost_usd'] += float(billing.get('cost_usd') or 0)
            self.totals['balance'] = billing.get('balance')
            self.totals['calls'] += 1
            self.on_billing(dict(self.totals))
        if final.get('type') == 'error':
            self._fail(final.get('message') or 'The model call failed.', final.get('code') or 'model')
        res = dict(final.get('result') or {})
        res['cost_usd'] = float(billing.get('cost_usd') or 0)
        res.setdefault('elapsed_ms', int((time.time() - t0) * 1000))
        return res

    def record(self, phase, res):
        return float(res.get('cost_usd') or 0)

    def lookup_hardware(self, query):
        try:
            return auth.call('GET', f'{API}/hardware?q=' + urllib.parse.quote(str(query)[:200]),
                             base=self.base, timeout=30).get('text') or ''
        except (net.NetError, auth.AuthError):
            return 'Lookup unavailable. Use a stated assumption or ask the user to measure it.'

    # ------------------------------------------------------------------ programs
    def run(self, job_id, engine, code, spec=None, previous=None):
        if self.cancel.is_set():
            raise RunnerError('cancelled')
        try:
            return self.runner.run(job_id, engine, code, spec=spec, previous=previous, cancelled=self.cancel.is_set)
        except LocalRunnerError as e:
            raise RunnerError(str(e)) from None

    def artifact_path(self, rel):
        return self.runner.artifact_path(rel)

    def keep(self, job_id):
        self.runner.keep(job_id)
