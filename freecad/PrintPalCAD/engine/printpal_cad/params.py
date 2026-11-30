"""The tunable parameters of a CadQuery program.

The prompt puts them at the very top as `UPPER_CASE = value  # label`, with an
optional `[min:max]` or `[min:step:max]` range in the label. Same rules as the
web editor (parsePyParameters / applyPyParams in 3d-cad-modeler.html), so a
design behaves the same in every app.
"""
import json
import re

_LINE = re.compile(r'^([A-Z][A-Z0-9_]*)\s*=\s*([^#\n]+?)\s*(?:#\s*(.*))?$')
_NUM = re.compile(r'^[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$', re.I)
_RANGE = re.compile(r'\[([-\d.]+)\s*:\s*(?:([-\d.]+)\s*:\s*)?([-\d.]+)\]')


def parse(code):
    params = []
    in_doc = False
    for raw in (code or '').split('\n'):
        line = raw.strip()
        if in_doc:
            if '"""' in line or "'''" in line:
                in_doc = False
            continue
        if line.startswith(('"""', "'''")):
            if '"""' not in line[3:] and "'''" not in line[3:]:
                in_doc = True
            continue
        if not line or line.startswith('#') or re.match(r'^(import|from)\s', line):
            continue
        m = _LINE.match(raw)
        if not m:
            break
        name, value_str, comment = m.group(1), m.group(2).strip(), (m.group(3) or m.group(1)).strip()
        p = {'name': name, 'label': comment, 'type': 'number', 'value': 0}
        if _NUM.match(value_str):
            num = float(value_str)
            p['value'] = int(num) if re.match(r'^[-+]?\d+$', value_str) else num
            p['integer'] = bool(re.match(r'^[-+]?\d+$', value_str))
        elif value_str in ('True', 'False'):
            p.update(type='boolean', value=value_str == 'True')
        elif re.match(r'^([\'"]).*\1$', value_str):
            p.update(type='string', value=value_str[1:-1])
        else:
            continue
        rng = _RANGE.search(comment)
        if rng:
            lo, step, hi = rng.group(1), rng.group(2), rng.group(3)
            try:
                p['min'], p['max'] = float(lo), float(hi)
                if step is not None:
                    p['step'] = float(step)
            except ValueError:
                pass
            p['label'] = comment.replace(rng.group(0), '').strip() or name
        params.append(p)
    return params


def _literal(p, value):
    if p['type'] == 'boolean':
        return 'True' if value else 'False'
    if p['type'] == 'string':
        return json.dumps(str(value))
    num = float(value)
    if 'min' in p:
        num = max(p['min'], min(p['max'], num))
    if p.get('integer') and num == int(num):
        return str(int(num))
    return repr(round(num, 6))


def apply(code, values):
    """Program with the given parameter values written in (unknown names are ignored)."""
    out = code
    known = {p['name']: p for p in parse(code)}
    for name, value in (values or {}).items():
        p = known.get(name)
        if p is None:
            continue
        rx = re.compile(rf'^({re.escape(name)}\s*=\s*)([^#\n]+?)(\s*(#.*)?)$', re.M)
        out = rx.sub(lambda m: m.group(1) + _literal(p, value) + m.group(3), out, count=1)
    return out
