"""python -m printpal_cad serve | selftest | version"""
import json
import os
import sys


def _engine_root():
    from printpal_cad_client import paths
    return os.environ.get('PRINTPAL_ENGINE_ROOT') or paths.engine_root()


def selftest():
    """Install check: the libraries load, a program builds inside the sandbox,
    and the sandbox refuses network access and files outside its folders."""
    import tempfile
    import time
    import uuid
    from printpal_cad.local_runner import LocalRunner
    t0 = time.time()
    out = {'ok': False}
    engine_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    runner = LocalRunner(_engine_root(), engine_dir, warm=0)
    out['sandbox'] = runner.sandbox
    try:
        job = f'selftest_{uuid.uuid4().hex[:8]}'
        res = runner.run(job, 'cadquery', 'W = 30  # width [10:60]\n'
                         'result = cq.Workplane("XY").box(W, 20, 8, centered=(True, True, False))'
                         '.faces(">Z").workplane().hole(5)', spec={'envelope_mm': [30, 20, 8]})
        facts = (res.get('checks') or {}).get('facts') or {}
        out['build'] = {'ok': res.get('ok'), 'bbox': facts.get('bbox'), 'secs': res.get('secs'),
                        'error': (res.get('exec') or {}).get('error')}
        # Outside the engine's folders, like the rest of the user's files.
        secret_dir = tempfile.mkdtemp(prefix='selftest-', dir=os.path.dirname(os.path.realpath(_engine_root())))
        secret = os.path.join(secret_dir, 'secret.txt')
        with open(secret, 'w') as f:
            f.write('do not read')
        probes = {
            'network': 'import socket\nsocket.create_connection(("1.1.1.1", 443), timeout=3)',
            'read_home': f'open({secret!r}).read()',
            'write_home': f'cq.exporters.export(cq.Workplane().box(1,1,1), {os.path.join(secret_dir, "x.stl")!r})',
            'subprocess': 'import os\nos.system("echo hi")',
        }
        blocked = {}
        for name, code in probes.items():
            r = runner.run(f'{job}_{name}', 'cadquery', code + '\nresult = cq.Workplane().box(1, 1, 1)', render=False)
            blocked[name] = not (r.get('exec') or {}).get('ok')
        leaked = os.path.exists(os.path.join(secret_dir, 'x.stl'))
        blocked['write_home'] = blocked['write_home'] and not leaked
        import shutil
        shutil.rmtree(secret_dir, ignore_errors=True)
        for name in os.listdir(runner.artifacts):
            if name.startswith(job):
                shutil.rmtree(os.path.join(runner.artifacts, name), ignore_errors=True)
        out['blocked'] = blocked
        out['ok'] = bool(res.get('ok')) and all(blocked.values())
        if not out['ok']:
            out['error'] = out['build'].get('error') or 'sandbox check failed: ' + ', '.join(
                k for k, v in blocked.items() if not v)
    except Exception as e:  # noqa: BLE001
        out['error'] = f'{type(e).__name__}: {e}'
    finally:
        runner.close()
    out['secs'] = round(time.time() - t0, 1)
    print(json.dumps(out))
    return 0 if out['ok'] else 1


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'serve'
    if cmd == 'version':
        from printpal_cad import VERSION
        print(VERSION)
        return 0
    if cmd == 'selftest':
        return selftest()
    if cmd == 'serve':
        from printpal_cad import server
        server.main(_engine_root(), os.environ.get('PRINTPAL_HOST') or 'plugin')
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
