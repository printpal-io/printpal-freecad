"""The PrintPal AI CAD dock panel for FreeCAD (Qt)."""
import html
import os
import re
import time

import FreeCAD as App
import FreeCADGui as Gui

try:
    from PySide import QtCore, QtGui, QtWidgets
except ImportError:  # pragma: no cover - FreeCAD always ships the PySide shim
    from PySide6 import QtCore, QtGui, QtWidgets

from . import controller as c

BUY_URL = 'https://printpal.io/buy-credits?utm_source=freecad&utm_medium=addon'


def _reply_html(text):
    out, in_list = [], False
    for raw in html.escape(text or '').split('\n'):
        line = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', raw)
        if raw.lstrip().startswith('- '):
            if not in_list:
                out.append('<ul style="margin:2px 0 2px -20px">')
                in_list = True
            out.append(f'<li>{line.lstrip()[2:]}</li>')
            continue
        if in_list:
            out.append('</ul>')
            in_list = False
        out.append(f'<div>{line}</div>' if line else '<div>&nbsp;</div>')
    if in_list:
        out.append('</ul>')
    return ''.join(out)


class Panel(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName('PrintPalCADPanel')
        self.current_obj = None
        self.new_design = False
        self.pending = None          # session of a design that has no object yet (e.g. a clarifying question)
        self.busy = None
        self.cancel = None
        self.images = []
        self.account = None
        self.account_error = ''
        self.install = None
        self.signing_in = None
        self.param_widgets = {}
        self._runtime = None
        self._runtime_at = 0.0
        self._build()
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(150)
        self.refresh_account()
        self.render()

    # ------------------------------------------------------------------ layout
    def _build(self):
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        head = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel('<b>PrintPal AI CAD</b>')
        self.account_label = QtWidgets.QLabel('')
        self.account_label.setStyleSheet('color:#3730a3')
        self.sign_out_btn = QtWidgets.QPushButton('Sign out')
        self.sign_out_btn.setFlat(True)
        self.sign_out_btn.clicked.connect(self.sign_out)
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(self.account_label)
        head.addWidget(self.sign_out_btn)
        lay.addLayout(head)

        self.notice = QtWidgets.QLabel('')
        self.notice.setWordWrap(True)
        self.notice.setOpenExternalLinks(False)
        self.notice.linkActivated.connect(self._notice_link)
        lay.addWidget(self.notice)

        # setup / sign-in
        self.setup_box = QtWidgets.QGroupBox('Set up the AI CAD agent')
        sl = QtWidgets.QVBoxLayout(self.setup_box)
        self.setup_text = QtWidgets.QLabel('')
        self.setup_text.setWordWrap(True)
        self.install_btn = QtWidgets.QPushButton('Install CAD engine')
        self.install_btn.clicked.connect(self.install_engine)
        self.progress = QtWidgets.QProgressBar()
        self.progress.setRange(0, 100)
        self.progress_text = QtWidgets.QLabel('')
        self.cancel_install_btn = QtWidgets.QPushButton('Cancel')
        self.cancel_install_btn.clicked.connect(self._cancel_install)
        for w in (self.setup_text, self.install_btn, self.progress, self.progress_text, self.cancel_install_btn):
            sl.addWidget(w)
        lay.addWidget(self.setup_box)

        self.signin_box = QtWidgets.QGroupBox('Sign in to PrintPal')
        gl = QtWidgets.QVBoxLayout(self.signin_box)
        txt = QtWidgets.QLabel('Designs use credits from your PrintPal account. One sign-in works for every '
                               'PrintPal CAD plugin on this computer.')
        txt.setWordWrap(True)
        self.sign_in_btn = QtWidgets.QPushButton('Sign in with PrintPal')
        self.sign_in_btn.clicked.connect(self.sign_in)
        self.sign_in_wait = QtWidgets.QLabel('Finish signing in in your browser…')
        keyrow = QtWidgets.QHBoxLayout()
        self.key_edit = QtWidgets.QLineEdit()
        self.key_edit.setPlaceholderText('or paste an API key (pp_live_…)')
        self.key_edit.setEchoMode(QtWidgets.QLineEdit.Password)
        key_btn = QtWidgets.QPushButton('Save key')
        key_btn.clicked.connect(self.save_key)
        keyrow.addWidget(self.key_edit, 1)
        keyrow.addWidget(key_btn)
        for w in (txt, self.sign_in_btn, self.sign_in_wait):
            gl.addWidget(w)
        gl.addLayout(keyrow)
        lay.addWidget(self.signin_box)

        # workspace
        self.work = QtWidgets.QWidget()
        wl = QtWidgets.QVBoxLayout(self.work)
        wl.setContentsMargins(0, 0, 0, 0)
        bar = QtWidgets.QHBoxLayout()
        self.design_label = QtWidgets.QLabel('New design')
        self.design_label.setWordWrap(True)
        self.new_btn = QtWidgets.QPushButton('New design')
        self.new_btn.setFlat(True)
        self.new_btn.clicked.connect(self.start_new)
        bar.addWidget(self.design_label, 1)
        bar.addWidget(self.new_btn)
        wl.addLayout(bar)
        self.log = QtWidgets.QTextBrowser()
        self.log.setOpenExternalLinks(False)
        self.log.setMinimumHeight(180)
        wl.addWidget(self.log, 1)
        self.busy_box = QtWidgets.QGroupBox()
        bl = QtWidgets.QHBoxLayout(self.busy_box)
        self.busy_label = QtWidgets.QLabel('')
        self.busy_label.setWordWrap(True)
        self.stop_btn = QtWidgets.QPushButton('Stop')
        self.stop_btn.clicked.connect(self.stop)
        bl.addWidget(self.busy_label, 1)
        bl.addWidget(self.stop_btn)
        wl.addWidget(self.busy_box)
        self.sugg_box = QtWidgets.QWidget()
        self.sugg_layout = QtWidgets.QVBoxLayout(self.sugg_box)
        self.sugg_layout.setContentsMargins(0, 0, 0, 0)
        wl.addWidget(self.sugg_box)
        self.prompt = QtWidgets.QPlainTextEdit()
        self.prompt.setPlaceholderText('Describe the part, with the measurements you know')
        self.prompt.setMaximumHeight(90)
        wl.addWidget(self.prompt)
        row = QtWidgets.QHBoxLayout()
        self.attach_btn = QtWidgets.QPushButton('Image…')
        self.attach_btn.clicked.connect(self.attach)
        self.model = QtWidgets.QComboBox()
        self.send_btn = QtWidgets.QPushButton('Design')
        self.send_btn.setDefault(True)
        self.send_btn.clicked.connect(self.send)
        row.addWidget(self.attach_btn)
        row.addWidget(self.model, 1)
        row.addWidget(self.send_btn)
        wl.addLayout(row)
        self.attach_label = QtWidgets.QLabel('')
        wl.addWidget(self.attach_label)
        hint = QtWidgets.QLabel('Uses credits from your PrintPal account. Parameter changes are free.')
        hint.setStyleSheet('color:#6b7280')
        hint.setWordWrap(True)
        wl.addWidget(hint)

        self.params_box = QtWidgets.QGroupBox('Parameters')
        pl = QtWidgets.QVBoxLayout(self.params_box)
        self.params_form = QtWidgets.QFormLayout()
        pl.addLayout(self.params_form)
        self.rebuild_btn = QtWidgets.QPushButton('Rebuild (no credits)')
        self.rebuild_btn.clicked.connect(self.rebuild)
        pl.addWidget(self.rebuild_btn)
        wl.addWidget(self.params_box)

        self.files_box = QtWidgets.QGroupBox('Files and program')
        fl = QtWidgets.QHBoxLayout(self.files_box)
        for kind, label in (('step', 'STEP'), ('3mf', '3MF'), ('stl', 'STL')):
            b = QtWidgets.QPushButton(f'Save {label}')
            b.clicked.connect(lambda _=False, k=kind: self.export(k))
            fl.addWidget(b)
        prog = QtWidgets.QPushButton('Program')
        prog.clicked.connect(self.show_program)
        fl.addWidget(prog)
        wl.addWidget(self.files_box)
        lay.addWidget(self.work, 1)

    # ------------------------------------------------------------------ state
    def runtime(self, force=False):
        if force or self._runtime is None or time.time() - self._runtime_at > 10:
            self._runtime = c.runtime_status()
            self._runtime_at = time.time()
        return self._runtime

    def session(self):
        if self.new_design:
            return self.pending
        if self.current_obj is not None:
            try:
                return c.load_session(self.current_obj)
            except (ReferenceError, RuntimeError):  # object deleted
                self.current_obj = None
        return self.pending

    def set_notice(self, text, kind='info', link=None):
        colors = {'info': '#eff6ff', 'success': '#ecfdf5', 'warning': '#fffbeb', 'error': '#fef2f2'}
        if not text:
            self.notice.hide()
            return
        extra = f' <a href="{link[1]}">{html.escape(link[0])}</a>' if link else ''
        self.notice.setText(html.escape(text) + extra)
        self.notice.setStyleSheet(f'background:{colors.get(kind, "#eff6ff")};padding:6px;border-radius:6px')
        self.notice.show()

    def _notice_link(self, href):
        if href == 'signin':
            self.sign_in()
        else:
            c.open_url(href)

    def _tick(self):
        changed = c.drain()
        self._track_selection()
        if self.busy:
            s = int(time.time() - self.busy['started'])
            steps = ''.join(f'✓ {html.escape(t)}<br>' for t in self.busy['timeline'][:-1][-4:])
            chars = f"<br><span style='color:#6b7280'>Model output: {self.busy['chars']:,} characters</span>" \
                if self.busy.get('chars') else ''
            self.busy_label.setText(f"{steps}<b>{html.escape(self.busy['label'])}</b> {s // 60}:{s % 60:02d}{chars}")
        if changed:
            self.render()

    def _track_selection(self):
        if self.busy:
            return
        try:
            sel = Gui.Selection.getSelection()
        except Exception:  # noqa: BLE001
            return
        for obj in sel:
            if hasattr(obj, 'PrintPalSession') and obj is not self.current_obj:
                self.current_obj, self.new_design, self.pending = obj, False, None
                self.render()
                return

    def render(self):
        rt = self.runtime()
        ready = rt.get('state') == 'ready' and not self.install
        who = c.auth.current()
        self.sign_out_btn.setVisible(bool(who))
        if who and self.account:
            credits = self.account.get('credits')
            self.account_label.setText(f"{who.get('username') or 'you'} · {credits:,} credits" if credits is not None
                                       else who.get('username', ''))
        else:
            self.account_label.setText(self.account_error[:50] if who else '')
        # setup
        self.setup_box.setVisible(not ready)
        installing = bool(self.install)
        self.install_btn.setVisible(not installing and rt.get('state') in ('missing', 'update', 'broken'))
        self.install_btn.setText({'missing': 'Install CAD engine', 'update': 'Update CAD engine'}.get(
            rt.get('state'), 'Repair CAD engine'))
        for w in (self.progress, self.progress_text, self.cancel_install_btn):
            w.setVisible(installing)
        if installing:
            self.progress.setValue(int((self.install.get('fraction') or 0) * 100))
            self.progress_text.setText(self.install.get('text') or '')
            self.setup_text.setText('Installing the CAD engine. You can keep working in FreeCAD.')
        elif rt.get('state') == 'missing':
            self.setup_text.setText(f"The CAD agent designs exact, printable parts and builds them on this computer. "
                                    f"It needs a one-time download of about {rt['download_mb']} MB "
                                    f"({rt['disk_mb'] / 1000:.1f} GB on disk), shared with PrintPal's Fusion 360 "
                                    "and Blender plugins.")
        else:
            self.setup_text.setText(rt.get('detail') or '')
        self.signin_box.setVisible(ready and not who)
        self.sign_in_btn.setVisible(not self.signing_in)
        self.sign_in_wait.setVisible(bool(self.signing_in))
        self.work.setVisible(ready and bool(who))
        if not (ready and who):
            return
        sess = self.session()
        editing = bool(sess and sess.get('code'))
        self.design_label.setText(f"<b>Editing</b> · {html.escape(sess.get('title') or 'Design')}" if editing
                                  else '<b>New design</b>' + (' · in progress' if sess else ''))
        self.new_btn.setVisible(bool(sess))
        self.send_btn.setText('Apply change' if editing else 'Design')
        self.prompt.setPlaceholderText('Describe a change to this part' if editing else
                                       'Describe the part, with the measurements you know')
        history = (sess or {}).get('history') or []
        parts = []
        for m in history:
            if m.get('role') == 'user':
                parts.append(f"<p style='background:#3b82f6;color:white;padding:6px;border-radius:6px'>"
                             f"{html.escape(m.get('content') or '')}</p>")
            else:
                parts.append(f"<div style='border:1px solid #e5e7eb;padding:6px;border-radius:6px'>"
                             f"{_reply_html(m.get('content'))}</div><br>")
        if self.busy and self.busy.get('message'):
            parts.append(f"<p style='background:#3b82f6;color:white;padding:6px'>{html.escape(self.busy['message'])}</p>")
        self.log.setHtml(''.join(parts) or "<span style='color:#6b7280'>Try: “A wall mount for a 120 × 40 mm router "
                                           "with two screw holes 80 mm apart”.</span>")
        self.log.moveCursor(QtGui.QTextCursor.End)
        self.busy_box.setVisible(bool(self.busy))
        self.stop_btn.setVisible(bool(self.busy) and self.busy.get('kind') == 'turn')
        for w in (self.prompt, self.send_btn, self.attach_btn, self.model, self.rebuild_btn):
            w.setEnabled(not self.busy)
        # suggestions
        while self.sugg_layout.count():
            item = self.sugg_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        if not self.busy:
            for s in (sess or {}).get('suggestions') or []:
                b = QtWidgets.QPushButton(s)
                b.setStyleSheet('text-align:left;color:#1d4ed8')
                b.setFlat(True)
                b.clicked.connect(lambda _=False, t=s: self.prompt.setPlainText(t))
                self.sugg_layout.addWidget(b)
        # models
        keep = self.model.currentData()
        self.model.blockSignals(True)
        self.model.clear()
        self.model.addItem('Default model', None)
        for m in (self.account or {}).get('models') or []:
            self.model.addItem(m.get('name', m['key']) + (' (recommended)' if m.get('default') else ''), m['key'])
        idx = self.model.findData(keep or (sess or {}).get('model_key'))
        self.model.setCurrentIndex(max(0, idx))
        self.model.blockSignals(False)
        self.attach_label.setText(f'{len(self.images)} image(s) attached' if self.images else '')
        self.attach_label.setVisible(bool(self.images))
        self._render_params(sess if editing else None)
        self.files_box.setVisible(editing)

    def _render_params(self, sess):
        while self.params_form.rowCount():
            self.params_form.removeRow(0)
        self.param_widgets = {}
        params = (sess or {}).get('params') or []
        self.params_box.setVisible(bool(params))
        obj = self.current_obj
        for p in params:
            prop = c.PARAM_PREFIX + p['name']
            value = getattr(obj, prop) if obj is not None and hasattr(obj, prop) else p['value']
            if p['type'] == 'boolean':
                w = QtWidgets.QCheckBox()
                w.setChecked(bool(value))
            elif p['type'] == 'string':
                w = QtWidgets.QLineEdit(str(value))
            elif p.get('integer'):
                w = QtWidgets.QSpinBox()
                w.setRange(int(p.get('min', -100000)), int(p.get('max', 100000)))
                w.setValue(int(value))
            else:
                w = QtWidgets.QDoubleSpinBox()
                w.setDecimals(2)
                w.setRange(float(p.get('min', -100000)), float(p.get('max', 100000)))
                w.setSingleStep(float(p.get('step') or 0.5))
                w.setValue(float(value))
            w.setEnabled(not self.busy)
            self.param_widgets[p['name']] = (w, p)
            self.params_form.addRow((p.get('label') or p['name'])[:40], w)

    def _param_values(self):
        out = {}
        for name, (w, p) in self.param_widgets.items():
            if p['type'] == 'boolean':
                out[name] = w.isChecked()
            elif p['type'] == 'string':
                out[name] = w.text()
            else:
                out[name] = w.value()
        return out

    # ------------------------------------------------------------------ account / engine
    def refresh_account(self):
        if not c.auth.current():
            self.account, self.account_error = None, ''
            return

        def done(info):
            self.account, self.account_error = info, ''

        def failed(e):
            self.account_error = c.message(e)

        c.background(c.auth.account, done, failed)

    def install_engine(self):
        c.stop_engine()
        self.install = {'fraction': 0.0, 'text': 'Starting', 'cancel': False}
        self.set_notice(None)

        def progress(frac, text):
            c.events.put(('progress', self._install_progress, (frac, text)))

        def done(_):
            self.install = None
            self.runtime(force=True)
            self.set_notice('The CAD engine is installed.', 'success')

        def failed(e):
            self.install = None
            self.runtime(force=True)
            self.set_notice(c.message(e), 'error')

        c.background(lambda: c.runtime.install(c.ENGINE_SRC, progress=progress,
                                               cancelled=lambda: bool(self.install and self.install['cancel'])),
                     done, failed)
        self.render()

    def _install_progress(self, arg):
        frac, text = arg
        if self.install:
            if frac is not None:
                self.install['fraction'] = frac
            self.install['text'] = text
            self.render()

    def _cancel_install(self):
        if self.install:
            self.install['cancel'] = True

    def sign_in(self):
        flag = {'cancel': False}
        self.signing_in = flag

        def done(info):
            self.signing_in = None
            self.refresh_account()
            self.set_notice(f"Signed in as {(info.get('user') or {}).get('username', '')}.", 'success')

        def failed(e):
            self.signing_in = None
            if not isinstance(e, c.net.Cancelled):
                self.set_notice(c.message(e), 'error')

        c.background(lambda: c.auth.sign_in(c.webbrowser.open, app_name='FreeCAD', cancelled=lambda: flag['cancel']),
                     done, failed)
        self.render()

    def save_key(self):
        key = self.key_edit.text().strip()
        if not key:
            return

        def done(info):
            self.key_edit.clear()
            self.refresh_account()
            self.set_notice('API key saved.', 'success')

        c.background(lambda: c.auth.set_api_key(key), done, lambda e: self.set_notice(c.message(e), 'error'))

    def sign_out(self):
        c.background(c.auth.sign_out, lambda _: self.refresh_account(), lambda e: None)
        self.account = None

    # ------------------------------------------------------------------ designs
    def start_new(self):
        self.new_design, self.pending, self.images = True, None, []
        self.set_notice(None)
        self.render()

    def attach(self):
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(self, 'Attach a photo or drawing', '',
                                                          'Images (*.png *.jpg *.jpeg *.webp)')
        self.images = (self.images + list(paths))[:4]
        self.render()

    def send(self, message=None, model_key=None):
        msg = (message or self.prompt.toPlainText()).strip()
        if not msg or self.busy:
            return False
        doc = App.ActiveDocument or App.newDocument('PrintPal')
        sess = self.session() or c.new_session()
        self.busy = {'kind': 'turn', 'label': 'Starting', 'started': time.time(), 'timeline': [], 'chars': 0,
                     'message': msg}
        images, self.images = self.images, []
        self.prompt.clear()
        self.set_notice(None)

        def progress(data):
            kind = data.get('type')
            if not self.busy:
                return
            if kind == 'agent':
                label = c.PHASES.get(data.get('phase'), data.get('phase', ''))
                if data.get('attempt', 1) > 1 and data.get('phase') == 'building':
                    label += f" (try {data['attempt']})"
                self.busy['label'] = label
                self.busy['timeline'].append(label)
            elif kind == 'stream':
                self.busy['chars'] = data.get('chars', 0) + data.get('reasoning_chars', 0)
            elif kind == 'billing' and self.account:
                self.account['credits'] = data.get('balance')

        def done(result):
            self.busy = None
            try:
                obj = c.apply_turn(doc, sess, msg, result)
            except Exception as e:  # noqa: BLE001
                c.log(c.traceback.format_exc())
                self.set_notice(f'The design was made but could not be added to FreeCAD: {e}', 'error')
                obj = None
            info = result.get('agent') or {}
            if obj is not None:
                self.current_obj, self.new_design, self.pending = obj, False, None
                Gui.Selection.clearSelection()
                Gui.Selection.addSelection(obj)
                Gui.SendMsgToActiveView('ViewFit')
                used = (result.get('billing') or {}).get('credits_charged')
                self.set_notice(f"{sess.get('title') or 'Design'} is ready" + (f' ({used} credits).' if used else '.')
                                if info.get('passed') else 'Built, but some checks still fail. See the reply.',
                                'success' if info.get('passed') else 'warning')
            else:
                if self.current_obj is None or self.new_design:
                    self.pending, self.new_design = sess, True
                code = result.get('error_code') or ''
                if not info.get('clarify'):
                    self.set_notice({'credits': 'Not enough credits for this design.',
                                     'auth': 'Sign in to PrintPal again.'}.get(code, 'No model was made this time. '
                                                                                      'See the reply.'), 'error',
                                    ('Buy credits', BUY_URL) if code == 'credits' else
                                    ('Sign in', 'signin') if code == 'auth' else None)
            self.refresh_account()

        def failed(e):
            self.busy = None
            code = getattr(e, 'code', '') or ''
            self.set_notice('Stopped.' if code == 'cancelled' else c.message(e),
                            'info' if code == 'cancelled' else 'error',
                            ('Buy credits', BUY_URL) if code == 'credits' else None)

        self.cancel = c.start_turn(sess, msg, images, model_key or self.model.currentData(), progress, done, failed)
        self.render()
        return True

    def stop(self):
        if self.cancel:
            self.cancel()

    def rebuild(self, values=None):
        obj, sess = self.current_obj, self.session()
        if obj is None or not sess or self.busy:
            return False
        values = values if values is not None else self._param_values()
        self.busy = {'kind': 'run', 'label': 'Rebuilding', 'started': time.time(), 'timeline': [], 'chars': 0}

        def done(res):
            self.busy = None
            if not res.get('ok'):
                self.set_notice('Could not rebuild: ' + ((res.get('exec') or {}).get('error') or 'unknown error'),
                                'error')
                return
            sess.update(code=res['code'], facts=(res.get('checks') or {}).get('facts'), params=res.get('params'),
                        artifacts=res.get('artifacts'), artifacts_code=res['code'])
            c.place(obj.Document, sess, res['artifacts']['step'])
            fails = (res.get('checks') or {}).get('failures') or []
            self.set_notice('Rebuilt.' if not fails else 'Rebuilt, with problems: ' + '; '.join(fails)[:300],
                            'success' if not fails else 'warning')

        def failed(e):
            self.busy = None
            self.set_notice(c.message(e), 'error')

        c.rebuild(sess, values, done, failed)
        self.render()
        return True

    def export(self, kind, dest=None):
        obj, sess = self.current_obj, self.session()
        if obj is None or not sess:
            return False
        if dest is None:
            name = re.sub(r'[^\w\- ]+', '', sess.get('title') or 'design').strip() or 'design'
            dest, _ = QtWidgets.QFileDialog.getSaveFileName(self, 'Save the design', f'{name}.{kind}',
                                                            f'{kind.upper()} (*.{kind})')
            if not dest:
                return False

        def done(res):
            self.busy = None
            sess['artifacts'] = res.get('artifacts') or sess.get('artifacts')
            sess['artifacts_code'] = sess.get('code')
            c.save_session(obj, sess)
            self.set_notice(f'Saved {os.path.basename(res["path"])}.', 'success')

        def failed(e):
            self.busy = None
            self.set_notice(c.message(e), 'error')

        self.busy = {'kind': 'export', 'label': 'Saving', 'started': time.time(), 'timeline': [], 'chars': 0}
        c.export(sess, kind, dest, done, failed)
        self.render()
        return True

    def show_program(self):
        sess = self.session()
        if not sess:
            return
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle(f"{sess.get('title') or 'Design'}: CadQuery program")
        lay = QtWidgets.QVBoxLayout(dlg)
        text = QtWidgets.QPlainTextEdit(sess.get('code') or '')
        text.setReadOnly(True)
        text.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.FixedFont))
        lay.addWidget(text)
        dlg.resize(640, 480)
        dlg.show()


_dock = {'widget': None}


def show():
    mw = Gui.getMainWindow()
    dock = mw.findChild(QtWidgets.QDockWidget, 'PrintPalCADDock')
    if dock is None:
        dock = QtWidgets.QDockWidget('PrintPal AI CAD', mw)
        dock.setObjectName('PrintPalCADDock')
        panel = Panel()
        dock.setWidget(panel)
        mw.addDockWidget(QtCore.Qt.RightDockWidgetArea, dock)
        _dock['widget'] = panel
    dock.show()
    dock.raise_()
    return _dock['widget']
