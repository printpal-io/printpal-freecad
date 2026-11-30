"""PrintPal account for the CAD plugins: an API key, or a browser sign-in.

Credentials live in one file per user (owner-only permissions), keyed by the
server they belong to, and are shared by every CAD app and the engine. OAuth
refresh tokens rotate on every use, so refreshes take a file lock: two apps
refreshing at once would otherwise lose the account.
"""
import base64
import hashlib
import html
import http.server
import json
import os
import secrets
import threading
import time
import urllib.parse

from . import locks, net, paths

CLIENT_ID = 'printpal-cad-desktop'
SCOPE = 'cad:agent'
REDIRECT_PORTS = (53682, 53683, 53684)
API = '/api/ai-cad/plugin/v1'
PROTOCOL_HEADER = {'X-PrintPal-Protocol': '1'}


class AuthError(Exception):
    def __init__(self, message, code='auth'):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- storage

def _lock():
    return locks.FileLock(paths.credentials_path() + '.lock')


def _read_all():
    try:
        with open(paths.credentials_path(), encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_all(data):
    path = paths.credentials_path()
    paths.ensure_dir(os.path.dirname(path))
    tmp = f'{path}.{os.getpid()}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(data, f)
    os.replace(tmp, path)
    if os.name != 'nt':
        os.chmod(path, 0o600)


def _get(base):
    entry = (_read_all().get('accounts') or {}).get(base)
    return entry if isinstance(entry, dict) else None


def _put(base, entry):
    data = _read_all()
    accounts = data.get('accounts') if isinstance(data.get('accounts'), dict) else {}
    if entry is None:
        accounts.pop(base, None)
    else:
        accounts[base] = entry
    data['accounts'] = accounts
    data['version'] = 1
    _write_all(data)


def current(base=None):
    """{'kind': 'api_key'|'oauth', 'username': ...} without secrets, or None."""
    entry = _get(base or paths.base_url())
    if not entry:
        return None
    return {'kind': entry.get('kind'), 'username': entry.get('username') or '',
            'key_hint': (entry.get('api_key') or '')[-4:] if entry.get('kind') == 'api_key' else ''}


# --------------------------------------------------------------------------- tokens

def _token_request(base, form):
    return net.request('POST', f'{base}/oauth/token', form=dict(form, client_id=CLIENT_ID), timeout=30)


def _refresh_locked(base, entry):
    if not entry.get('refresh_token'):
        _put(base, None)
        raise AuthError('Your PrintPal sign-in expired. Sign in again in the plugin settings.')
    try:
        tok = _token_request(base, {'grant_type': 'refresh_token', 'refresh_token': entry['refresh_token']})
    except net.NetError as e:
        if e.status in (400, 401):
            _put(base, None)
            raise AuthError('Your PrintPal sign-in expired. Sign in again in the plugin settings.') from None
        raise
    entry = dict(entry, access_token=tok['access_token'],
                 refresh_token=tok.get('refresh_token') or entry['refresh_token'],
                 expires_at=time.time() + int(tok.get('expires_in') or 3600))
    _put(base, entry)
    return entry


def auth_headers(base=None, force_refresh=False):
    """Headers carrying the stored credential, refreshing an OAuth token that
    expires within a minute (or right away when *force_refresh*)."""
    base = base or paths.base_url()
    entry = _get(base)
    if not entry:
        raise AuthError('Sign in to PrintPal or add your API key in the plugin settings.', 'auth_required')
    if entry.get('kind') == 'api_key':
        return dict(PROTOCOL_HEADER, **{'X-API-Key': entry['api_key']})
    if force_refresh or float(entry.get('expires_at') or 0) - time.time() < 60:
        seen = entry.get('access_token')
        with _lock():
            entry = _get(base)
            if not entry:
                raise AuthError('Sign in to PrintPal in the plugin settings.', 'auth_required')
            # Another app may have refreshed while we waited for the lock.
            if entry.get('access_token') == seen or float(entry.get('expires_at') or 0) - time.time() < 60:
                entry = _refresh_locked(base, entry)
    return dict(PROTOCOL_HEADER, Authorization=f"Bearer {entry['access_token']}")


def call(method, path, base=None, **kw):
    """Authenticated JSON request to the plugin API, refreshing once on 401."""
    base = base or paths.base_url()
    for attempt in range(2):
        try:
            return net.request(method, f'{base}{path}', headers=auth_headers(base, force_refresh=attempt > 0), **kw)
        except net.NetError as e:
            if e.status == 401 and attempt == 0 and (_get(base) or {}).get('kind') == 'oauth':
                continue
            raise
    raise AssertionError('unreachable')


def account(base=None):
    return call('GET', f'{API}/account', base=base, timeout=30)


# --------------------------------------------------------------------------- API key

def set_api_key(key, base=None):
    """Validate *key* against PrintPal and store it. Returns the account."""
    base = base or paths.base_url()
    key = (key or '').strip()
    if not key:
        raise AuthError('Paste your PrintPal API key first.', 'auth_required')
    try:
        info = net.request('GET', f'{base}{API}/account', headers=dict(PROTOCOL_HEADER, **{'X-API-Key': key}),
                           timeout=30)
    except net.NetError as e:
        if e.status in (401, 403):
            raise AuthError(str(e) or 'PrintPal did not accept this API key.') from None
        raise
    with _lock():
        _put(base, {'kind': 'api_key', 'api_key': key, 'username': (info.get('user') or {}).get('username', '')})
    return info


# --------------------------------------------------------------------------- browser sign-in

_PAGE = """<!doctype html><meta charset="utf-8"><title>PrintPal</title>
<body style="font-family:-apple-system,Segoe UI,sans-serif;display:flex;align-items:center;justify-content:center;
height:100vh;margin:0;background:#f7f5f2;color:#222"><div style="text-align:center;max-width:28em">
<h2>{title}</h2><p>{text}</p></div></body>"""


class _Callback(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != '/callback':
            self.send_error(404)
            return
        params = dict(urllib.parse.parse_qsl(parsed.query))
        self.server.result = params
        ok = 'code' in params and params.get('state') == self.server.expected_state
        title = 'You are signed in' if ok else 'Sign-in did not finish'
        text = (f'Return to {html.escape(self.server.app_name)}. You can close this tab.' if ok else
                html.escape(params.get('error_description') or params.get('error') or 'Try again from the plugin.'))
        body = _PAGE.format(title=title, text=text).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _listen():
    for port in REDIRECT_PORTS:
        try:
            return http.server.HTTPServer(('127.0.0.1', port), _Callback), port
        except OSError:
            continue
    raise AuthError('Could not open a local port for sign-in (53682-53684 are busy). Close other sign-in '
                    'windows or use an API key instead.')


def sign_in(open_url, app_name='your CAD app', base=None, cancelled=None, timeout=300):
    """Browser sign-in (OAuth 2.1 authorization code + PKCE, loopback redirect).
    Blocks until the browser returns, so call it off the UI thread. Returns
    the account."""
    base = base or paths.base_url()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    state = secrets.token_urlsafe(24)
    server, port = _listen()
    server.expected_state = state
    server.app_name = app_name
    server.result = None
    server.timeout = 0.5
    redirect_uri = f'http://127.0.0.1:{port}/callback'
    url = f'{base}/oauth/authorize?' + urllib.parse.urlencode({
        'response_type': 'code', 'client_id': CLIENT_ID, 'redirect_uri': redirect_uri, 'scope': SCOPE,
        'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256'})
    try:
        open_url(url)
        deadline = time.time() + timeout
        while server.result is None:
            if cancelled and cancelled():
                raise net.Cancelled()
            if time.time() > deadline:
                raise AuthError('Sign-in timed out. Start it again from the plugin settings.')
            server.handle_request()
    finally:
        server.server_close()
    result = server.result
    if result.get('state') != state:
        raise AuthError('Sign-in failed a security check. Start it again from the plugin.')
    if 'code' not in result:
        raise AuthError(result.get('error_description') or 'Sign-in was cancelled.')
    tok = _token_request(base, {'grant_type': 'authorization_code', 'code': result['code'],
                                'redirect_uri': redirect_uri, 'code_verifier': verifier})
    entry = {'kind': 'oauth', 'access_token': tok['access_token'], 'refresh_token': tok.get('refresh_token'),
             'expires_at': time.time() + int(tok.get('expires_in') or 3600), 'username': ''}
    with _lock():
        _put(base, entry)
    info = account(base)
    with _lock():
        stored = _get(base) or entry
        stored['username'] = (info.get('user') or {}).get('username', '')
        _put(base, stored)
    return info


def sign_out(base=None):
    base = base or paths.base_url()
    with _lock():
        entry = _get(base)
        _put(base, None)
    if entry and entry.get('kind') == 'oauth' and entry.get('refresh_token'):
        try:
            net.request('POST', f'{base}/oauth/revoke', timeout=15,
                        form={'token': entry['refresh_token'], 'token_type_hint': 'refresh_token',
                              'client_id': CLIENT_ID})
        except net.NetError:
            pass


def start_sign_in_thread(open_url, on_done, app_name='your CAD app', base=None):
    """sign_in on a background thread; on_done(account_or_None, error_or_None)
    runs on that thread (hosts marshal it to their UI thread)."""
    flag = {'cancel': False}

    def work():
        try:
            info = sign_in(open_url, app_name=app_name, base=base, cancelled=lambda: flag['cancel'])
        except Exception as e:  # noqa: BLE001
            on_done(None, e)
        else:
            on_done(info, None)

    threading.Thread(target=work, daemon=True, name='printpal-sign-in').start()
    return lambda: flag.update(cancel=True)
