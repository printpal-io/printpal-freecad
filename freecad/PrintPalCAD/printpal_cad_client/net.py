"""HTTPS for the plugins and the engine: JSON requests, file downloads and
server-sent-event streams, on urllib only."""
import json
import os
import socket
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

from . import VERSION, paths

SECRET_HEADERS = {'x-api-key', 'authorization'}
USER_AGENT = f'PrintPal-CAD/{VERSION} ({sys.platform}; Python {sys.version.split()[0]})'


class NetError(Exception):
    """A failure whose message is meant for the user."""

    def __init__(self, message, status=0, code='network', body=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.body = body or {}


class Cancelled(Exception):
    pass


_ctx = None


def _macos_system_roots():
    """PEM bundle of the macOS system roots, for embedded Pythons that ship
    without a CA store of their own."""
    dest = os.path.join(paths.ensure_dir(paths.data_root()), 'system-roots.pem')
    try:
        if os.path.getsize(dest) > 10_000:
            return dest
    except OSError:
        pass
    out = subprocess.run(['/usr/bin/security', 'find-certificate', '-a', '-p',
                          '/System/Library/Keychains/SystemRootCertificates.keychain'],
                         capture_output=True, timeout=30, check=True).stdout
    with open(dest, 'wb') as f:
        f.write(out)
    return dest


def ssl_context():
    """The OS trust store when possible (corporate proxies with custom roots
    keep working), then certifi, then Python's defaults."""
    global _ctx
    if _ctx is not None:
        return _ctx
    try:
        import truststore
        _ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        return _ctx
    except Exception:  # noqa: BLE001
        pass
    try:
        import certifi
        _ctx = ssl.create_default_context(cafile=certifi.where())
        return _ctx
    except Exception:  # noqa: BLE001
        pass
    ctx = ssl.create_default_context()
    if sys.platform == 'darwin' and not ctx.get_ca_certs():
        try:
            ctx.load_verify_locations(_macos_system_roots())
        except Exception:  # noqa: BLE001
            pass
    _ctx = ctx
    return _ctx


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow https -> http, and drop credentials when the host changes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url)
        new_parts = urllib.parse.urlsplit(newurl)
        if old.scheme == 'https' and new_parts.scheme != 'https':
            raise NetError('The server redirected to an insecure address, so the request was stopped.')
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and new_parts.netloc.lower() != old.netloc.lower():
            for name in [k for k in new.headers if k.lower() in SECRET_HEADERS]:
                del new.headers[name]
        return new


_opener = None


def _open(req, timeout):
    global _opener
    if _opener is None:
        _opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl_context()), _SafeRedirect)
    return _opener.open(req, timeout=timeout)


def _error_from(e):
    raw = e.read() if e.fp else b''
    try:
        body = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    message = body.get('message') or body.get('error_description') or body.get('error') or f'HTTP {e.code}'
    code = body.get('error') if isinstance(body.get('error'), str) else 'http'
    return NetError(str(message), status=e.code, code=code, body=body)


def _host(url):
    return urllib.parse.urlsplit(url).netloc or url


def request(method, url, *, body=None, form=None, headers=None, timeout=60):
    hdrs = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
    hdrs.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        hdrs['Content-Type'] = 'application/json'
    elif form is not None:
        data = urllib.parse.urlencode(form).encode('utf-8')
        hdrs['Content-Type'] = 'application/x-www-form-urlencoded'
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _open(req, timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        raise _error_from(e) from None
    except urllib.error.URLError as e:
        raise NetError(f'Could not reach {_host(url)} ({e.reason}). Check your internet connection.') from None
    except (socket.timeout, TimeoutError):
        raise NetError(f'{_host(url)} did not answer in time. Try again.') from None
    try:
        payload = json.loads(raw.decode('utf-8')) if raw else {}
    except (ValueError, UnicodeDecodeError):
        raise NetError(f'Unexpected response from {_host(url)}.') from None
    return payload


def download(url, dest, *, progress=None, cancelled=None, timeout=60):
    """Stream *url* to *dest* through a .part file. progress(done, total)."""
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    tmp = dest + '.part'
    try:
        with _open(req, timeout) as resp, open(tmp, 'wb') as fh:
            length = resp.headers.get('Content-Length')
            total = int(length) if length and length.isdigit() else None
            done = 0
            while True:
                if cancelled and cancelled():
                    raise Cancelled()
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        os.replace(tmp, dest)
    except urllib.error.HTTPError as e:
        raise NetError(f'Download failed (HTTP {e.code}).', status=e.code) from None
    except urllib.error.URLError as e:
        raise NetError(f'Download failed ({e.reason}). Check your internet connection.') from None
    except (socket.timeout, TimeoutError):
        raise NetError('The download stalled. Try again.') from None
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def stream_events(url, body, *, headers=None, on_event=None, cancelled=None, timeout=90):
    """POST a JSON body and read a text/event-stream response. Each `data:`
    line is parsed and passed to on_event. The server sends a comment every
    10 s, so *timeout* only fires when the connection is really dead."""
    hdrs = {'User-Agent': USER_AGENT, 'Accept': 'text/event-stream', 'Content-Type': 'application/json'}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=json.dumps(body).encode('utf-8'), headers=hdrs, method='POST')
    try:
        resp = _open(req, timeout)
    except urllib.error.HTTPError as e:
        raise _error_from(e) from None
    except urllib.error.URLError as e:
        raise NetError(f'Could not reach {_host(url)} ({e.reason}). Check your internet connection.') from None
    except (socket.timeout, TimeoutError):
        raise NetError(f'{_host(url)} did not answer in time. Try again.') from None
    got_data = False
    try:
        while True:
            if cancelled and cancelled():
                raise Cancelled()
            try:
                line = resp.readline()
            except (socket.timeout, TimeoutError):
                raise NetError('The connection to PrintPal stalled. Try again.', code='stalled') from None
            except OSError as e:
                raise NetError(f'The connection to PrintPal dropped ({e}).', code='dropped') from None
            if not line:
                break
            line = line.decode('utf-8', 'replace').rstrip('\r\n')
            if not line.startswith('data:'):
                continue
            try:
                event = json.loads(line[5:].strip())
            except ValueError:
                continue
            got_data = True
            if on_event:
                on_event(event)
    finally:
        resp.close()
    return got_data
