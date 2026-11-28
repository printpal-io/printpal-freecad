# Copied from frontend/apps/ai_cad/agent.py by build.py: edit the original.
"""AI CAD agent v2: the measured design loop.

One user turn = spec + program from the model -> execute -> measured checks ->
(vision) review of the rendered views -> targeted repair, until the checks pass
or the turn budget runs out. Progress streams through `emit`.

Standard library only, and no imports from the web app: the same file runs in
the Celery worker (apps.ai_cad.backends.ServerBackend: OpenRouter + cad-runner)
and, copied by the plugin build, inside the desktop CAD plugins' local engine
(model calls through printpal.io, programs executed on the user's machine).

A backend provides:
    complete(purpose, messages, *, engine, request_text, emit=None, effort=None,
             max_out=None, tools=False, json_mode=False) -> dict
        purpose is 'design' or 'review'; the backend adds the system prompt.
        Returns {text, usage, resolved_model, upstream_id, finish, elapsed_ms,
        tool_calls}. Raises LLMError.
    lookup_hardware(query) -> str
    run(job_id, engine, code, spec=None, previous=None) -> dict
        {ok, exec, checks, artifacts}. Raises RunnerError.
    artifact_path(rel) -> str | None
    keep(job_id) -> None
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

LANG = {'cadquery': 'python', 'openscad': 'openscad'}

MAX_LLM_CALLS = int(os.environ.get('AI_CAD_V2_MAX_LLM_CALLS', '5'))
MAX_RUNS = int(os.environ.get('AI_CAD_V2_MAX_RUNS', '6'))
MAX_WALL_S = int(os.environ.get('AI_CAD_V2_MAX_WALL_S', '540'))
MAX_TURN_COST_USD = float(os.environ.get('AI_CAD_V2_TURN_COST_CAP_USD', '2.50'))
HISTORY_MSGS = 12

HARDWARE_TOOL = {
    'type': 'function',
    'function': {
        'name': 'lookup_hardware',
        'description': 'Exact dimensions of standard parts (boards like Arduino/Raspberry Pi/ESP32, NEMA motors, '
                       'screws, nuts, heat-set inserts, bearings, GoPro mounts, VESA, connector cutouts).',
        'parameters': {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']},
    },
}


class LLMError(RuntimeError):
    pass


class RunnerError(RuntimeError):
    pass


# --------------------------------------------------------------------------- parsing

CODE_RX = {
    'cadquery': re.compile(r'```(?:python|py)\s*\n([\s\S]*?)```', re.I),
    'openscad': re.compile(r'```(?:openscad|scad)\s*\n([\s\S]*?)```', re.I),
}
JSON_RX = re.compile(r'```json\s*\n([\s\S]*?)```', re.I)


def parse_reply(text, engine):
    text = text or ''
    spec = clarify = None
    for m in JSON_RX.finditer(text):
        try:
            obj = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get('clarify'):
            clarify = [str(q) for q in obj['clarify']][:3]
        elif isinstance(obj, dict):
            spec = obj
    m = CODE_RX[engine].search(text)
    code = m.group(1).strip() if m else None
    prose = JSON_RX.sub('', CODE_RX[engine].sub('', text)).strip()
    prose = re.sub(r'```[\s\S]*?```', '', prose).strip()
    return spec, code, clarify, prose[:600]


# --------------------------------------------------------------------------- loop

@dataclass
class TurnContext:
    job_uid: str
    user_message: str
    engine: str
    model: Any                      # needs .vision; registry.ModelSpec on the server
    backend: Any
    images: list = field(default_factory=list)
    current_code: str = ''
    history: list = field(default_factory=list)
    previous_spec: Optional[dict] = None
    previous_facts: Optional[dict] = None
    bed_mm: Optional[list] = None
    # Runner job ids are '<artifact_prefix>-<attempt>'; the web app derives
    # artifact ownership from this prefix (see /api/ai-cad/artifacts).
    artifact_prefix: Optional[str] = None


@dataclass
class Budget:
    llm_calls: int = 0
    runs: int = 0
    cost_usd: float = 0.0
    started: float = field(default_factory=time.time)

    def can_call(self):
        return (self.llm_calls < MAX_LLM_CALLS and self.cost_usd < MAX_TURN_COST_USD
                and time.time() - self.started < MAX_WALL_S)

    def can_run(self):
        return self.runs < MAX_RUNS and time.time() - self.started < MAX_WALL_S


def _image_blocks(images, limit=4):
    out = []
    for img in images or []:
        if isinstance(img, str) and (img.startswith('data:image/') or img.startswith('https://')):
            out.append({'type': 'image_url', 'image_url': {'url': img}})
        if len(out) >= limit:
            break
    return out


def _strip_code(text):
    return re.sub(r'```(?:python|py|openscad|scad)\s*\n[\s\S]*?```',
                  '[program omitted: CURRENT CODE is the source of truth]', text or '')


def request_text(ctx: TurnContext):
    """What the request is about, for picking reference notes: this message and
    the user's recent ones."""
    return ' '.join([ctx.user_message] + [
        str(m.get('content') or '')[:400] for m in ctx.history[-4:] if m.get('role') == 'user'])


def build_messages(ctx: TurnContext):
    """Conversation for a design call, without the system prompt (the backend adds it)."""
    msgs = []
    if ctx.current_code and ctx.current_code.strip():
        lang = LANG[ctx.engine]
        note = f'CURRENT CODE ({ctx.engine}). Edit this program; it is the source of truth:\n```{lang}\n{ctx.current_code[:200000]}\n```'
        if ctx.previous_spec:
            note += '\nCURRENT SPEC:\n```json\n' + json.dumps(ctx.previous_spec)[:6000] + '\n```'
        if ctx.previous_facts:
            f = ctx.previous_facts
            note += (f"\nLast measured: bbox {f.get('bbox')} mm, {f.get('parts')} piece(s), "
                     f"watertight {f.get('watertight')}.")
        msgs.append({'role': 'user', 'content': note})
        msgs.append({'role': 'assistant', 'content': 'Understood. I will edit that program.'})
    ref_images = []
    for m in ctx.history:
        if m.get('role') == 'user' and m.get('images'):
            ref_images = m['images']
            break
    hist = [m for m in ctx.history if m.get('role') in ('user', 'assistant')]
    if hist and hist[-1]['role'] == 'user' and str(hist[-1].get('content') or '').strip() == ctx.user_message.strip():
        hist = hist[:-1]  # the editor sends the current message as the last history entry too
    for m in hist[-HISTORY_MSGS:]:
        text = str(m.get('content') or '')
        if m['role'] == 'assistant':
            text = _strip_code(text)[:4000]
            if text.strip():
                msgs.append({'role': 'assistant', 'content': text})
        elif text.strip():
            msgs.append({'role': 'user', 'content': text[:4000]})
    imgs = _image_blocks(ctx.images) or ([] if not ref_images else _image_blocks(ref_images, 2))
    if imgs and ref_images and not ctx.images:
        user_text = ctx.user_message + '\n\n(The image(s) attached are the original reference from earlier.)'
    else:
        user_text = ctx.user_message
    content = [{'type': 'text', 'text': user_text}] + imgs if imgs and ctx.model.vision else user_text
    msgs.append({'role': 'user', 'content': content})
    return msgs, (ctx.images or ref_images)


def _facts_line(facts):
    return (f"bbox {facts.get('bbox')} mm, {facts.get('parts')} piece(s), watertight "
            f"{'yes' if facts.get('watertight') else 'no'}, walls p05 {facts.get('wall_p05_mm')} mm, "
            f"overhang {facts.get('overhang_pct')}%")


def _repair_message(attempt, run, kind):
    if kind == 'exec':
        ex = run.get('exec') or {}
        trace = '\n'.join(ex.get('trace') or [])
        return (f"Attempt {attempt} failed to run:\n{(ex.get('error') or 'unknown error')[:1500]}\n{trace}\n"
                'Fix it with the least change and reply with the full spec and the complete program.')
    ch = run['checks']
    lines = [f"Measured report for attempt {attempt}: {_facts_line(ch['facts'])}.", 'Problems to fix:']
    lines += [f'- {f}' for f in ch.get('failures', [])]
    if kind == 'review':
        lines = [f"Measured checks passed ({_facts_line(ch['facts'])}), but a review of the rendered views "
                 'found:'] + [f'- {i}' for i in run.get('review_issues', [])]
    if ch.get('changes'):
        lines.append('Measured changes vs the previous version (keep only what the user asked for):')
        lines += [f'- {c}' for c in ch['changes']]
    lines.append('Fix these with the least change and reply with the full spec and the complete program.')
    return '\n'.join(lines)


def _review(ctx, budget, record, render_png, spec, facts, ref_images):
    try:
        with open(render_png, 'rb') as f:
            sheet = 'data:image/png;base64,' + base64.b64encode(f.read()).decode()
    except OSError:
        return None
    content = [{'type': 'text', 'text': (
        f'Request: {ctx.user_message[:2500]}\n\nDesign spec: {json.dumps(spec)[:3000]}\n\n'
        f'Measured: {_facts_line(facts)}.\n\nThe first image is the rendered model'
        + ('; the following image(s) are the user\'s reference.' if ref_images else '.'))},
        {'type': 'image_url', 'image_url': {'url': sheet}}] + _image_blocks(ref_images, 2)
    budget.llm_calls += 1
    res = ctx.backend.complete('review', [{'role': 'user', 'content': content}], engine=ctx.engine,
                               request_text=ctx.user_message, effort='low', max_out=8000, json_mode=True)
    budget.cost_usd += record('review', res) or 0
    try:
        m = re.search(r'\{[\s\S]*\}', res['text'])
        verdict = json.loads(m.group(0)) if m else {}
    except ValueError:
        verdict = {}
    issues = [str(i) for i in verdict.get('issues') or []][:4]
    return {'verdict': 'fix' if verdict.get('verdict') == 'fix' and issues else 'pass', 'issues': issues}


def should_review(ctx, spec, images):
    if not ctx.model.vision:
        return False
    if images:
        return True
    tier = (spec or {}).get('tier')
    return tier == 'complex' or (spec or {}).get('csg_feasible') is False or not (ctx.current_code or '').strip()


def run_turn(ctx: TurnContext, emit: Callable[[dict], None], record: Callable[[str, dict], float],
             can_afford: Callable[[], bool] = lambda: True):
    """Run one user turn. `record(phase, llm_result)` bills an LLM call and
    returns its USD cost. Returns the final payload (also emitted as `done`)."""
    backend = ctx.backend
    budget = Budget()
    msgs, ref_images = build_messages(ctx)
    about = request_text(ctx)
    attempts = []
    best = None
    reviewed = False
    clarify = None
    last_prose = ''
    phase = 'designing'
    error = None

    def design_call():
        budget.llm_calls += 1
        return backend.complete('design', msgs, engine=ctx.engine, request_text=about, emit=emit, tools=True)

    while budget.can_call():
        if not can_afford():
            error = 'Your credit balance ran out during this turn.'
            break
        emit({'type': 'agent', 'phase': phase, 'attempt': len(attempts) + 1,
              'elapsed_ms': int((time.time() - budget.started) * 1000)})
        if attempts:
            emit({'type': 'reset'})
        try:
            res = design_call()
        except LLMError as e:
            error = str(e)
            break
        budget.cost_usd += record('generate' if not attempts else 'repair', res) or 0
        rounds = 0
        while res.get('tool_calls') and rounds < 2 and budget.can_call():
            rounds += 1
            calls = res['tool_calls']
            msgs.append({'role': 'assistant', 'content': res['text'] or None, 'tool_calls': [
                {'id': c['id'] or f'call_{i}', 'type': 'function',
                 'function': {'name': c['name'], 'arguments': c['args'] or '{}'}} for i, c in enumerate(calls)]})
            for i, c in enumerate(calls):
                try:
                    q = json.loads(c['args'] or '{}').get('query', '')
                except ValueError:
                    q = c['args']
                emit({'type': 'agent', 'phase': 'looking_up', 'detail': str(q)[:80]})
                msgs.append({'role': 'tool', 'tool_call_id': c['id'] or f'call_{i}',
                             'content': backend.lookup_hardware(q)})
            try:
                res = design_call()
            except LLMError as e:
                error = str(e)
                break
            budget.cost_usd += record('generate', res) or 0
        if error:
            break
        spec, code, clarify, prose = parse_reply(res['text'], ctx.engine)
        last_prose = prose or last_prose
        if clarify and not code:
            break
        clarify = None
        if not code:
            msgs += [{'role': 'assistant', 'content': res['text'] or '(empty reply)'},
                     {'role': 'user', 'content': 'Reply with the json spec and the complete program.'}]
            phase = 'repairing'
            continue
        if res.get('finish') in ('length', 'max_tokens'):
            msgs += [{'role': 'assistant', 'content': res['text']},
                     {'role': 'user', 'content': 'Your reply was cut off. Reply again with a shorter, complete '
                                                 'program (drop non-essential comments).'}]
            phase = 'repairing'
            continue
        if not budget.can_run():
            break
        spec = spec or {}
        if ctx.bed_mm and not spec.get('bed_mm'):
            spec['bed_mm'] = ctx.bed_mm
        n = len(attempts) + 1
        emit({'type': 'agent', 'phase': 'building', 'attempt': n,
              'elapsed_ms': int((time.time() - budget.started) * 1000)})
        budget.runs += 1
        try:
            run = backend.run(f'{ctx.artifact_prefix or ctx.job_uid}-{n}', ctx.engine, code, spec=spec,
                              previous=ctx.previous_facts)
        except RunnerError as e:
            error = f'The geometry engine is unavailable ({e}).'
            break
        run.update({'n': n, 'code': code, 'spec': spec})
        attempts.append(run)
        checks = run.get('checks') or {}
        ex = run.get('exec') or {}
        emit({'type': 'attempt', 'n': n, 'exec_ok': bool(ex.get('ok')),
              'error': (ex.get('error') or '')[:300] or None,
              'failures': checks.get('failures', []), 'warnings': checks.get('warnings', []),
              'facts': {k: (checks.get('facts') or {}).get(k) for k in ('bbox', 'parts', 'watertight', 'wall_p05_mm')}})
        if not ex.get('ok'):
            msgs += [{'role': 'assistant', 'content': res['text']},
                     {'role': 'user', 'content': _repair_message(n, run, 'exec')}]
            phase = 'repairing'
            continue
        if best is None or len(checks.get('failures', [])) <= len(best['checks'].get('failures', [])):
            best = run
        if checks.get('failures'):
            msgs += [{'role': 'assistant', 'content': res['text']},
                     {'role': 'user', 'content': _repair_message(n, run, 'checks')}]
            phase = 'repairing'
            continue
        if not reviewed and should_review(ctx, spec, ref_images) and budget.can_call() and \
                (run.get('artifacts') or {}).get('png'):
            reviewed = True
            emit({'type': 'agent', 'phase': 'reviewing', 'attempt': n,
                  'elapsed_ms': int((time.time() - budget.started) * 1000)})
            png = backend.artifact_path(run['artifacts']['png'])
            try:
                verdict = _review(ctx, budget, record, png, spec, checks['facts'], ref_images) if png else None
            except LLMError:
                verdict = None
            run['review'] = verdict
            if verdict and verdict['verdict'] == 'fix' and budget.can_call():
                run['review_issues'] = verdict['issues']
                emit({'type': 'attempt', 'n': n, 'review': verdict})
                msgs += [{'role': 'assistant', 'content': res['text']},
                         {'role': 'user', 'content': _repair_message(n, run, 'review')}]
                phase = 'repairing'
                continue
        break
    final = None
    for a in reversed(attempts):
        if (a.get('checks') or {}).get('passed'):
            final = a
            break
    final = final or best
    payload = finalize(ctx, final, attempts, budget, clarify, last_prose, error)
    emit({'type': 'agent', 'phase': 'done', 'elapsed_ms': int((time.time() - budget.started) * 1000)})
    return payload


def finalize(ctx, final, attempts, budget, clarify, prose, error):
    """Assistant message + structured payload for the client and history."""
    if clarify:
        content = '\n'.join(['I need one detail before building:'] + [f'- {q}' for q in clarify])
        return {'message': content, 'code': '', 'agent': {
            'version': 2, 'engine': ctx.engine, 'clarify': clarify, 'attempts': len(attempts),
            'cost_usd': round(budget.cost_usd, 4)}}
    if not final:
        last = attempts[-1] if attempts else {}
        why = error or ((last.get('exec') or {}).get('error')) or 'the model did not produce a runnable program'
        content = f"I couldn't produce a working model this turn: {why}"
        return {'message': content, 'code': last.get('code') or '', 'error': error, 'agent': {
            'version': 2, 'engine': ctx.engine, 'attempts': len(attempts), 'passed': False,
            'cost_usd': round(budget.cost_usd, 4), 'error': why}}
    spec = final.get('spec') or {}
    checks = final.get('checks') or {}
    facts = checks.get('facts') or {}
    passed = bool(checks.get('passed'))
    title = spec.get('title') or 'Design'
    bbox = facts.get('bbox') or []
    lines = [f"**{title}**: {' × '.join(f'{v:g}' for v in bbox)} mm, {facts.get('parts')} piece(s)"
             + ('' if passed else ' (not all checks pass)')]
    if prose:
        lines.append(prose)
    if spec.get('assumptions'):
        lines.append('Assumptions:\n' + '\n'.join(f'- {a}' for a in spec['assumptions'][:8]))
    if not passed:
        lines.append('Still unresolved:\n' + '\n'.join(f'- {f}' for f in checks.get('failures', [])))
    elif final.get('review_issues'):
        lines.append('Review notes I could not address in this turn:\n'
                     + '\n'.join(f'- {i}' for i in final['review_issues']))
    if checks.get('warnings'):
        lines.append('Notes:\n' + '\n'.join(f'- {w}' for w in checks['warnings']))
    if spec.get('csg_feasible') is False:
        lines.append('For organic, sculpted shapes PrintPal\'s AI 3D generator usually does better.')
    ctx.backend.keep(f"{ctx.artifact_prefix or ctx.job_uid}-{final['n']}")
    review = final.get('review')
    return {'message': '\n\n'.join(lines), 'code': final['code'], 'agent': {
        'version': 2,
        'engine': ctx.engine,
        'title': title,
        'spec': spec,
        'passed': passed,
        'checks': {k: checks.get(k) for k in ('failures', 'warnings', 'changes')},
        'facts': facts,
        'artifacts': final.get('artifacts') or {},
        'exec': {k: (final.get('exec') or {}).get(k) for k in ('brep_valid', 'solids', 'exec_secs')},
        'review': review,
        'suggestions': [str(s) for s in (spec.get('suggestions') or [])][:3],
        'attempts': len(attempts),
        'attempt_log': [{'n': a['n'], 'exec_ok': bool((a.get('exec') or {}).get('ok')),
                         'failures': (a.get('checks') or {}).get('failures'),
                         'review': (a.get('review') or {}).get('issues')} for a in attempts],
        'llm_calls': budget.llm_calls,
        'cost_usd': round(budget.cost_usd, 4),
        'elapsed_s': round(time.time() - budget.started, 1),
        'organic_handoff': spec.get('csg_feasible') is False,
        'error': error,
    }}
