"""PrintPal AI CAD for FreeCAD: designs, engine and account (no Qt here).

A design is one Part::Feature holding the exact solid from the engine's STEP.
Its conversation and program live in the hidden PrintPalData property and its
parameters are real properties (group "PrintPal parameters"), so they save
with the .FCStd and can be edited in the property view.

Blocking work runs on threads and hands results back through `events`, a
queue the panel drains on a Qt timer, so FreeCAD is only touched on the main
thread.
"""
import json
import os
import queue
import shutil
import threading
import time
import traceback
import uuid
import webbrowser

import FreeCAD as App

from .lib.printpal_cad_client import auth, engine as cad_engine, net, paths, runtime

VERSION = '1.0.0'
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE_SRC = os.path.join(ROOT, 'engine')
GROUP = 'PrintPal'
PARAM_GROUP = 'PrintPal parameters'
PARAM_PREFIX = 'pp_'
HISTORY_KEEP = 24
PHASES = {'designing': 'Designing', 'looking_up': 'Looking up dimensions', 'building': 'Building',
          'reviewing': 'Reviewing the result', 'repairing': 'Fixing problems', 'done': 'Finishing'}

events = queue.Queue()
_engine = {'proc': None}


def log(msg):
    try:
        d = paths.ensure_dir(os.path.join(runtime.root(), 'logs'))
        with open(os.path.join(d, 'freecad-addon.log'), 'a', encoding='utf-8') as f:
            f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + str(msg).rstrip() + '\n')
    except OSError:
        pass


def message(error):
    if isinstance(error, net.Cancelled):
        return 'Stopped.'
    if isinstance(error, (net.NetError, auth.AuthError, runtime.InstallError, cad_engine.EngineError)):
        return str(error)
    return f'Something went wrong: {error}'


def background(work, on_done=None, on_error=None):
    """work() on a thread; on_done(result) / on_error(exc) later on the main thread."""
    def run():
        try:
            result = work()
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, (net.NetError, auth.AuthError, runtime.InstallError, cad_engine.EngineError,
                                  net.Cancelled)):
                log(traceback.format_exc())
            events.put(('call', on_error, e))
        else:
            events.put(('call', on_done, result))
    threading.Thread(target=run, daemon=True, name='printpal-cad').start()


def drain():
    """Run queued main-thread callbacks. Returns True if anything happened."""
    did = False
    while True:
        try:
            kind, fn, arg = events.get_nowait()
        except queue.Empty:
            return did
        did = True
        if kind == 'call' and fn:
            try:
                fn(arg)
            except Exception:  # noqa: BLE001
                log(traceback.format_exc())
        elif kind == 'progress' and fn:
            fn(arg)


def engine():
    if _engine['proc'] is None:
        _engine['proc'] = cad_engine.Engine(ENGINE_SRC, host='freecad', host_version='.'.join(App.Version()[:3]),
                                            plugin_version=VERSION, log=log)
    return _engine['proc']


def stop_engine():
    proc, _engine['proc'] = _engine['proc'], None
    if proc is not None:
        proc.stop()


def runtime_status():
    return runtime.status(ENGINE_SRC)


def open_url(url):
    if isinstance(url, str) and url.startswith('https://'):
        webbrowser.open(url)


# ---------------------------------------------------------------------------
# Designs in the document
# ---------------------------------------------------------------------------
def design_objects(doc, sid=None):
    if doc is None:
        return []
    return [o for o in doc.Objects if hasattr(o, 'PrintPalSession') and (sid is None or o.PrintPalSession == sid)]


def load_session(obj):
    if obj is None or not hasattr(obj, 'PrintPalData'):
        return None
    try:
        data = json.loads(obj.PrintPalData or '{}')
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get('id') else None


def save_session(obj, sess):
    obj.PrintPalData = json.dumps(sess)


def _ensure_props(obj, sid):
    if not hasattr(obj, 'PrintPalSession'):
        obj.addProperty('App::PropertyString', 'PrintPalSession', GROUP, 'PrintPal AI CAD design id')
        obj.addProperty('App::PropertyString', 'PrintPalData', GROUP, 'Conversation and program')
        obj.setEditorMode('PrintPalSession', 1)
        obj.setEditorMode('PrintPalData', 2)
    obj.PrintPalSession = sid


def write_params(obj, params):
    keep = {PARAM_PREFIX + p['name'] for p in params}
    for prop in list(obj.PropertiesList):
        if prop.startswith(PARAM_PREFIX) and prop not in keep and obj.getGroupOfProperty(prop) == PARAM_GROUP:
            obj.removeProperty(prop)
    for p in params:
        prop = PARAM_PREFIX + p['name']
        kind = {'boolean': 'App::PropertyBool', 'string': 'App::PropertyString'}.get(
            p['type'], 'App::PropertyInteger' if p.get('integer') else 'App::PropertyFloat')
        if hasattr(obj, prop) and obj.getTypeIdOfProperty(prop) != kind:
            obj.removeProperty(prop)
        if not hasattr(obj, prop):
            obj.addProperty(kind, prop, PARAM_GROUP, p.get('label') or p['name'])
        value = p['value']
        setattr(obj, prop, bool(value) if p['type'] == 'boolean' else str(value) if p['type'] == 'string'
                else int(value) if p.get('integer') else float(value))


def read_params(obj, sess):
    values = {}
    for p in sess.get('params') or []:
        prop = PARAM_PREFIX + p['name']
        if hasattr(obj, prop):
            values[p['name']] = getattr(obj, prop)
    return values


def place(doc, sess, step_path):
    """Exact solid from the STEP into a Part::Feature; an existing design keeps
    its object (placement, colour, links) and just gets the new shape."""
    import Part
    shape = Part.read(step_path)
    objs = design_objects(doc, sess['id'])
    if objs:
        obj = objs[0]
    else:
        obj = doc.addObject('Part::Feature', 'PrintPalDesign')
        _ensure_props(obj, sess['id'])
    obj.Shape = shape
    obj.Label = (sess.get('title') or 'PrintPal design')[:60]
    save_session(obj, sess)
    write_params(obj, sess.get('params') or [])
    doc.recompute()
    return obj


# ---------------------------------------------------------------------------
# Turns, rebuilds, files
# ---------------------------------------------------------------------------
def new_session():
    return {'id': str(uuid.uuid4()), 'title': '', 'code': '', 'history': [], 'created': time.time()}


def start_turn(sess, msg, images, model_key, on_progress, on_done, on_error):
    """Returns a cancel function."""
    box = {'rid': None}

    def work():
        eng = engine()
        if not eng.alive:
            eng.start()
        done_ev = threading.Event()

        def on_event(ev, data):
            if ev == 'progress':
                events.put(('progress', on_progress, data))
            else:
                box.update(event=ev, data=data)
                done_ev.set()

        params = {'session': {k: sess.get(k) for k in ('id', 'code', 'spec', 'facts', 'history')},
                  'message': msg, 'images': images[:4]}
        if model_key:
            params['model_key'] = model_key
        box['rid'] = eng.request('turn', params, on_event)
        done_ev.wait(1200)
        if box.get('event') != 'result':
            err = cad_engine.EngineError((box.get('data') or {}).get('message') or 'The CAD engine stopped.')
            err.code = (box.get('data') or {}).get('code')
            raise err
        return box['data']

    background(work, on_done, on_error)
    return lambda: box['rid'] and _engine['proc'] and _engine['proc'].cancel(box['rid'])


def apply_turn(doc, sess, msg, result):
    """Record the turn in the session and bring the geometry in. Returns the object or None."""
    info = result.get('agent') or {}
    entry = {'role': 'user', 'content': msg}
    if result.get('images'):
        entry['images'] = result['images'][:2]
    sess.setdefault('history', []).append(entry)
    sess['history'].append({'role': 'assistant', 'content': result.get('message') or ''})
    sess['history'] = sess['history'][-HISTORY_KEEP:]
    sess['suggestions'] = info.get('suggestions') or []
    code = result.get('code') or ''
    step = (result.get('artifacts') or {}).get('step')
    if code and step and os.path.isfile(step):
        sess.update(code=code, spec=info.get('spec') or sess.get('spec'), facts=info.get('facts'),
                    title=info.get('title') or sess.get('title') or 'Design', params=result.get('params') or [],
                    model_key=result.get('model_key'), artifacts=result.get('artifacts'), artifacts_code=code)
        return place(doc, sess, step)
    objs = design_objects(doc, sess['id'])
    if objs:
        save_session(objs[0], sess)
    return None


def rebuild(sess, values, on_done, on_error):
    def work():
        eng = engine()
        code = eng.call('apply_params', {'code': sess['code'], 'values': values})['code']
        return eng.call('run', {'session_id': sess['id'], 'code': code, 'spec': sess.get('spec'),
                                'previous': sess.get('facts')}, timeout=300)
    background(work, on_done, on_error)


def export(sess, kind, dest, on_done, on_error):
    src = (sess.get('artifacts') or {}).get(kind)
    if src and os.path.isfile(src) and sess.get('artifacts_code') == sess.get('code'):
        shutil.copyfile(src, dest)
        on_done({'path': dest, 'artifacts': sess.get('artifacts')})
        return

    def work():
        res = engine().call('run', {'session_id': sess['id'], 'code': sess['code'], 'spec': sess.get('spec')},
                            timeout=300)
        path = (res.get('artifacts') or {}).get(kind)
        if not res.get('ok') or not path:
            raise cad_engine.EngineError('Could not build the file: ' + ((res.get('exec') or {}).get('error') or
                                                                         'unknown error'))
        shutil.copyfile(path, dest)
        return {'path': dest, 'artifacts': res.get('artifacts')}

    background(work, on_done, on_error)
