import importlib.util
import ctypes
import hashlib
import json
import http.client
import os
import queue
import signal
import subprocess
import tempfile
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('semantic_web_server', ROOT / 'app/webui/server.py')
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def owned_test_pid_alive(pid):
    if os.name == 'nt':
        api = ctypes.windll.kernel32
        api.OpenProcess.restype = ctypes.c_void_p
        handle = api.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            api.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
            return code.value == 259
        finally:
            api.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    proc_stat = Path('/proc') / str(pid) / 'stat'
    if proc_stat.is_file() and proc_stat.read_text().split(') ', 1)[1].startswith('Z'):
        return False
    return True


class WebSemanticTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.out = self.base / 'out.docx'
        self.out.write_bytes(b'docx')
        self.assets = self.out.with_suffix('.assets')
        self.assets.mkdir()
        (self.assets / 'f.png').write_bytes(b'PNG-LOCAL')
        self.ir = self.out.with_suffix('.semantic.json')
        self.document = {'schema_version': 1, 'source': {'path': 'private.pdf'},
            'blocks': [], 'quality': {}, 'formulas': [{'id': 'f-1', 'page': 0,
            'bbox': [0, 0, 10, 10], 'inline': False, 'crop': str(self.assets / 'f.png'),
            'latex': 'x', 'status': 'review', 'candidates': [{'engine': 'test', 'latex': 'x'}]}]}
        self.ir.write_text(json.dumps(self.document), encoding='utf-8')
        self.jid = 'a' * 12
        self.job = {'name': 'test.pdf', 'size': 1, 'pdf': str(self.base / 'source.pdf'),
            'out': str(self.out), 'semantic_path': str(self.ir), 'pipeline': 'semantic',
            'state': server.STATE_WARN, 'report': []}
        self.out_patch = patch.object(server, 'OUT_DIR', str(self.base))
        self.out_patch.start()
        server._jobs.clear()
        server._jobs[self.jid] = self.job
        self.httpd = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = 'http://127.0.0.1:%d' % self.httpd.server_port

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server._jobs.clear()
        self.out_patch.stop()
        self.tmp.cleanup()

    def request(self, path, data=None):
        req = urllib.request.Request(self.url + path,
            data=json.dumps(data).encode() if data is not None else None,
            headers={'Content-Type': 'application/json', 'X-CSRF-Token': server.CSRF_TOKEN})
        try:
            with urllib.request.urlopen(req) as result:
                return result.status, result.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def create_pdf_source(self):
        import fitz
        pdf = fitz.open()
        page = pdf.new_page()
        page.insert_text((40, 60), 'x')
        path = self.assets / 'source.pdf'
        pdf.save(path)
        pdf.close()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.document['source'] = {'path': str(path), 'sha256': digest, 'pages': 1}
        self.ir.write_text(json.dumps(self.document), encoding='utf-8')
        return path, digest

    def test_lists_formula_without_leaking_local_paths_and_serves_owned_crop(self):
        status, raw = self.request('/api/formulas/' + self.jid)
        self.assertEqual(status, 200)
        self.assertNotIn(str(self.base).encode(), raw)
        self.assertNotIn(b'private.pdf', raw)
        formula = json.loads(raw)['formulas'][0]
        self.assertEqual(self.request(formula['crop_url']), (200, b'PNG-LOCAL'))

    def test_post_rejects_cross_origin_and_cross_site_requests(self):
        for headers in ({'Origin': 'https://attacker.example'},
                        {'Origin': 'http://127.0.0.1:1'},
                        {'Origin': 'null'}, {'Sec-Fetch-Site': 'cross-site'}):
            headers['X-CSRF-Token'] = server.CSRF_TOKEN
            req = urllib.request.Request(self.url + '/api/convert', data=b'{}', headers=headers)
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(req)
            self.assertEqual(error.exception.code, 403)

    def test_post_rejects_duplicate_origin_headers(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.httpd.server_port)
        try:
            conn.putrequest('POST', '/api/convert')
            conn.putheader('Origin', self.url)
            conn.putheader('Origin', 'https://attacker.example')
            conn.putheader('X-CSRF-Token', server.CSRF_TOKEN)
            conn.putheader('Content-Length', '0')
            conn.endheaders()
            self.assertEqual(conn.getresponse().status, 403)
        finally:
            conn.close()

    def test_post_requires_csrf_token(self):
        for token in ('', 'wrong'):
            req = urllib.request.Request(self.url + '/api/convert', data=b'{}',
                                         headers={'X-CSRF-Token': token, 'Origin': self.url})
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(req)
            self.assertEqual(error.exception.code, 403)
        self.assertEqual(self.request('/api/convert', {})[0], 400)

    def test_non_ascii_csrf_token_is_rejected_without_disconnect(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.httpd.server_port)
        try:
            conn.request('POST', '/api/convert', body=b'{}', headers={'X-CSRF-Token': '\u00e9'})
            response = conn.getresponse()
            self.assertEqual(response.status, 403)
            response.read()
        finally:
            conn.close()

    def test_refuses_cross_job_crop_and_ir_paths(self):
        self.document['formulas'][0]['crop'] = str(self.base / 'secret.png')
        (self.base / 'secret.png').write_bytes(b'SECRET')
        self.ir.write_text(json.dumps(self.document), encoding='utf-8')
        self.assertEqual(self.request('/api/formula-crop/' + self.jid + '/f-1')[0], 404)
        self.job['semantic_path'] = str(self.base / 'other.semantic.json')
        Path(self.job['semantic_path']).write_text(self.ir.read_text(), encoding='utf-8')
        self.assertEqual(self.request('/api/formulas/' + self.jid)[0], 400)
        for value in ['bad-id', '../secret', self.jid + '/extra']:
            self.assertIn(self.request('/api/formulas/' + value)[0], (400, 404))

    def test_review_and_reexport_delegate_only_registered_paths(self):
        with patch.object(server, 'run_semantic_command', return_value={'ok': True, 'out': str(self.out),
                'semantic_path': str(self.ir), 'quality': {'counts': {'review': 0}}}) as run:
            code, _ = self.request('/api/formulas/' + self.jid, {'formula_id': 'f-1', 'latex': 'x^2'})
            self.assertEqual(code, 200)
            args = run.call_args.args[0]
            self.assertIn(str(self.ir), args)
            self.assertIn('--formula-id', args)
            self.assertNotIn('--reexport', args)
            code, _ = self.request('/api/reexport/' + self.jid, {})
            self.assertEqual(code, 200)
            self.assertIn('--reexport', run.call_args.args[0])

    def test_real_cli_review_and_reexport_produce_native_equation(self):
        self.document['blocks'] = [{'id': 'b-1', 'type': 'formula', 'page': 0,
            'bbox': [0, 0, 10, 10], 'formula_id': 'f-1'}]
        self.ir.write_text(json.dumps(self.document), encoding='utf-8')
        with patch.dict(server.os.environ, {'SEMANTIC_PYTHON': sys.executable}):
            code, body = self.request('/api/formulas/' + self.jid, {'formula_id': 'f-1', 'latex': 'x^2'})
            self.assertEqual(code, 200, body)
            self.assertTrue(json.loads(self.ir.read_text(encoding='utf-8'))['formulas'][0]['reviewed'])
            self.assertTrue(self.job['needs_reexport'])
            code, body = self.request('/api/reexport/' + self.jid, {})
            self.assertEqual(code, 200, body)
            self.assertFalse(self.job['needs_reexport'])
            with ZipFile(self.out) as archive:
                self.assertIn(b'<m:oMath', archive.read('word/document.xml'))

    def test_cli_review_accepts_formula_starting_with_minus(self):
        with patch.dict(server.os.environ, {'SEMANTIC_PYTHON': sys.executable}):
            code, body = self.request('/api/formulas/' + self.jid, {'formula_id': 'f-1', 'latex': '-x'})
            self.assertEqual(code, 200, body)

    def test_failed_job_cannot_read_or_modify_later_same_name_job(self):
        first, second = self.jid, 'b' * 12
        for jid in (first, second):
            server._jobs[jid] = {'name': 'same-name.pdf', 'size': 1,
                'pdf': str(self.base / (jid + '.pdf')), 'out': '',
                'state': server.STATE_WAIT, 'report': []}

        def convert(arguments):
            if Path(arguments[0]).stem == first:
                return {'ok': False, 'refuse': 'inference failed'}
            output = Path(arguments[arguments.index('--out') + 1])
            output.write_bytes(b'B-DOCX')
            assets = output.with_suffix('.assets')
            assets.mkdir(exist_ok=True)
            (assets / 'f.png').write_bytes(b'B-CROP')
            document = json.loads(json.dumps(self.document))
            document['formulas'][0]['crop'] = str(assets / 'f.png')
            ir = output.with_suffix('.semantic.json')
            ir.write_text(json.dumps(document), encoding='utf-8')
            return {'ok': True, 'out': str(output), 'semantic_path': str(ir)}

        for jid in (first, second):
            pending = queue.Queue()
            with patch.object(server, '_q', pending), patch.object(server, 'ensure_worker'), \
                    patch.object(server, 'run_semantic_command', side_effect=convert), \
                    patch.object(server, 'word_gate_check', return_value=('skip', 'test')):
                self.assertEqual(self.request('/api/convert', {'ids': [jid], 'pipeline': 'semantic'})[0], 202)
                pending.put(None)
                server._worker()

        a, b = server._jobs[first], server._jobs[second]
        before = Path(b['semantic_path']).read_bytes()
        with self.subTest(operation='read failed A'):
            self.assertEqual(self.request('/api/formulas/' + first)[0], 404)
        with self.subTest(operation='crop failed A'):
            self.assertEqual(self.request('/api/formula-crop/' + first + '/f-1')[0], 404)
        with self.subTest(operation='modify failed A'), \
                patch.dict(server.os.environ, {'SEMANTIC_PYTHON': sys.executable}):
            self.assertEqual(self.request('/api/formulas/' + first, {'formula_id': 'f-1', 'latex': 'stolen'})[0], 404)
        with self.subTest(operation='B unchanged'):
            self.assertEqual(Path(b['semantic_path']).read_bytes(), before)
        with self.subTest(operation='distinct reservations'):
            self.assertNotEqual(a['pending_out'], b['pending_out'])
            self.assertIn(first, Path(a['pending_out']).stem)
            self.assertIn(second, Path(b['pending_out']).stem)
        self.assertEqual(self.request('/api/formulas/' + second)[0], 200)

    def test_semantic_reservation_survives_absent_docx_and_all_sidecars(self):
        stem = self.base / ('reserved_' + self.jid)
        candidate = stem.with_suffix('.docx')
        for suffix in ('.semantic.json', '.progress.json', '.assets'):
            with self.subTest(sidecar=suffix):
                candidate.write_bytes(b'OLD-DOCX')
                if suffix == '.progress.json':
                    candidate.rename(self.base / 'moved.docx')
                else:
                    candidate.unlink()
                artifact = stem.with_suffix(suffix)
                if suffix == '.assets':
                    artifact.mkdir()
                else:
                    artifact.write_text('{}', encoding='utf-8')
                try:
                    job = {'name': 'reserved.pdf'}
                    with server._lock:
                        result = Path(server.reserve_semantic_output(self.jid, job))
                    self.assertNotEqual(result, candidate)
                    self.assertTrue(result.with_suffix('.assets').is_dir())
                    self.assertEqual(job['pending_out'], str(result))
                finally:
                    if artifact.is_dir():
                        artifact.rmdir()
                    else:
                        artifact.unlink()

    def test_semantic_reservation_checks_other_jobs_pending_output(self):
        candidate = self.base / ('pending_' + self.jid + '.docx')
        server._jobs['c' * 12] = {'pending_out': str(candidate)}
        with server._lock:
            reserved = Path(server.reserve_semantic_output(self.jid, {'name': 'pending.pdf'}))
        self.assertNotEqual(reserved, candidate)

    def test_semantic_reservation_failure_does_not_kill_worker(self):
        self.job.update(state=server.STATE_WAIT, layout='auto')
        pending = queue.Queue()
        pending.put(self.jid)
        pending.put(None)
        with patch.object(server, '_q', pending), \
                patch.object(server, 'reserve_semantic_output', side_effect=PermissionError('read only')), \
                patch.object(server, 'run_semantic_command') as run:
            server._worker()
            run.assert_not_called()
        self.assertEqual(self.job['state'], server.STATE_BAD)
        self.assertIn('read only', '\n'.join(self.job['report']))

    def test_busy_invalid_id_and_long_latex_rejected_before_launch(self):
        with patch.object(server, 'run_semantic_command') as run:
            for payload in [{'formula_id': 'missing', 'latex': 'x'},
                            {'formula_id': '../escape', 'latex': 'x'},
                            {'formula_id': 'f-1', 'latex': 'x' * 20001},
                            {'formula_id': 'f-1', 'keep_image': 'false'}]:
                self.assertEqual(self.request('/api/formulas/' + self.jid, payload)[0], 400)
            self.job['semantic_busy'] = True
            self.assertEqual(self.request('/api/reexport/' + self.jid, {})[0], 409)
            self.assertEqual(self.request('/api/formulas/' + self.jid, {'formula_id': 'f-1', 'latex': 'x'})[0], 409)
            run.assert_not_called()

    def test_semantic_cli_uses_configured_interpreter_and_exposes_invalid_json(self):
        with patch.dict(server.os.environ, {'SEMANTIC_PYTHON': 'gpu-python.exe'}), \
                patch.object(server.subprocess, 'Popen') as run:
            run.return_value.communicate.return_value = (b'not json', b'model unavailable')
            result = server.run_semantic_command(['input.pdf'])
            self.assertEqual(run.call_args.args[0][0], 'gpu-python.exe')
            self.assertFalse(result['ok'])
            self.assertIn('model unavailable', result['refuse'])

    def test_cli_accepts_pretty_json_after_engine_logs(self):
        with patch.object(server.subprocess, 'Popen') as run:
            run.return_value.communicate.return_value = (b'engine loaded\n{\n  "ok": true,\n  "route": "semantic"\n}\n', b'')
            self.assertTrue(server.run_semantic_command(['input.pdf'])['ok'])

    def test_semantic_timeout_terminates_real_owned_descendant(self):
        child_script = self.base / 'formula_worker.py'
        child_script.write_text('import time\ntime.sleep(60)\n', encoding='utf-8')
        parent_script = self.base / 'semantic_parent.py'
        parent_script.write_text(
            'import json, os, subprocess, sys, time\nfrom pathlib import Path\n'
            'child = subprocess.Popen([sys.executable, str(Path(__file__).with_name("formula_worker.py"))], '
            'stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
            'Path(sys.argv[1]).write_text(json.dumps({"parent":os.getpid(),"child":child.pid}))\n'
            'time.sleep(60)\n', encoding='utf-8')
        manifest = self.base / 'owned-pids.json'
        pids = {}
        try:
            with patch.object(server, 'SEMANTIC_CLI', str(parent_script)), \
                    patch.dict(server.os.environ, {'SEMANTIC_PYTHON': sys.executable}):
                start = time.monotonic()
                result = server.run_semantic_command([str(manifest)], timeout=2)
                elapsed = time.monotonic() - start
            self.assertFalse(result['ok'])
            self.assertIn('超时', result['refuse'])
            self.assertLess(elapsed, 12)
            self.assertTrue(manifest.is_file(), 'child process was not started')
            pids = json.loads(manifest.read_text())
            for role, pid in pids.items():
                with self.subTest(role=role, pid=pid):
                    self.assertFalse(owned_test_pid_alive(pid), 'timed-out owned process survived')
        finally:
            if not pids and manifest.is_file():
                pids = json.loads(manifest.read_text())
            # Cleanup only exact PIDs created by this disposable test fixture.
            for pid in pids.values():
                if owned_test_pid_alive(pid):
                    if os.name == 'nt':
                        subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                    else:
                        os.kill(pid, signal.SIGKILL)

    def test_real_semantic_runner_retains_multiline_json_protocol(self):
        script = self.base / 'protocol.py'
        script.write_text('import json\nprint("engine ready")\n'
            'print(json.dumps({"ok":True,"route":"semantic","value":17}, indent=2))\n', encoding='utf-8')
        with patch.object(server, 'SEMANTIC_CLI', str(script)), \
                patch.dict(server.os.environ, {'SEMANTIC_PYTHON': sys.executable}):
            result = server.run_semantic_command([], timeout=5)
        self.assertTrue(result['ok'])
        self.assertEqual(result['value'], 17)

    def test_failed_cleanup_does_not_block_on_reader_owned_pipe_close(self):
        with patch.object(server.subprocess, 'Popen') as launch, \
                patch.object(server, '_stop_semantic_process_tree', return_value='taskkill failed'):
            process = launch.return_value
            process.communicate.side_effect = [subprocess.TimeoutExpired('owned', 1),
                                              subprocess.TimeoutExpired('owned', 5)]
            result = server.run_semantic_command([], timeout=1)
            self.assertFalse(result['ok'])
            self.assertIn('taskkill failed', result['refuse'])
            # On Windows communicate uses daemon reader threads. Closing a
            # BufferedReader while another thread holds its read lock can hang.
            process.stdout.close.assert_not_called()
            process.stderr.close.assert_not_called()

    def test_convert_opt_in_validates_options_and_preserves_legacy_default(self):
        self.job['state'] = server.STATE_WAIT
        with patch.object(server, 'ensure_worker'), patch.object(server._q, 'put'):
            code, _ = self.request('/api/convert', {'ids': [self.jid], 'pipeline': 'semantic', 'engine': 'docling', 'device': 'cuda'})
            self.assertEqual(code, 202)
            self.assertEqual(self.job['pipeline'], 'semantic')
            self.assertEqual(self.job['engine'], 'docling')
            self.assertEqual(self.job['device'], 'cuda')
            self.assertEqual(self.request('/api/convert', {'ids': [self.jid], 'pipeline': 'unknown'})[0], 400)
            code, _ = self.request('/api/convert', {'ids': [self.jid]})
            self.assertEqual(code, 202)
            self.assertEqual(self.job['pipeline'], 'legacy')

    def test_ui_has_opt_in_review_and_offline_renderer(self):
        status, raw = self.request('/')
        self.assertEqual(status, 200)
        html = raw.decode('utf-8')
        self.assertIn('高质量重建（试验）', html)
        self.assertIn('id="formula-review"', html)
        self.assertIn('id="review-next"', html)
        self.assertIn('vendor/katex/katex.min.js', html)
        self.assertNotIn('https://', html)
        self.assertNotIn('http://', html)
        self.assertEqual(self.request('/vendor/katex/fonts/KaTeX_Main-Regular.woff2')[0], 200)

    def test_ui_has_three_column_workbench_blind_mode_and_shortcuts(self):
        status, raw = self.request('/')
        self.assertEqual(status, 200)
        html = raw.decode('utf-8')
        for marker in (
                'data-nav="workbench"', 'id="pane-workbench"',
                'id="wb-pdf-column"', 'id="wb-result-column"',
                'id="wb-preview-column"', 'id="wb-page-image"',
                'id="wb-formula-image"', 'id="wb-candidates"',
                'id="wb-latex"', 'id="wb-preview"', 'id="wb-progress"',
                'id="wb-blind-mode"', 'id="wb-page-overlay"',
                'id="wb-undo"', 'id="wb-export-word"',
                'id="wb-comparison-save"', 'id="wb-comparison-action"'):
            with self.subTest(marker=marker):
                self.assertIn(marker, html)
        status, raw = self.request('/workbench.js')
        self.assertEqual(status, 200)
        script = raw.decode('utf-8')
        self.assertIn('wbHandleShortcut', script)
        self.assertIn("ctrlKey", script)
        self.assertIn('isEditable', script)
        self.assertIn('#pane-workbench', script)
        self.assertIn('is-blind-first-pass', script)
        status, raw = self.request('/app.css')
        self.assertEqual(status, 200)
        self.assertIn('#pane-workbench.is-blind-first-pass', raw.decode('utf-8'))

    def test_status_rediscovers_completed_semantic_output_after_restart(self):
        self.create_pdf_source()
        server._jobs.clear()

        status, body = self.request('/api/status')
        self.assertEqual(status, 200, body)
        items = json.loads(body)['items']
        discovered = [
            (jid, item) for jid, item in items.items()
            if item.get('semantic_available') and item.get('out_name') == 'out.docx'
        ]
        self.assertEqual(len(discovered), 1)
        jid, item = discovered[0]
        self.assertEqual(item['pipeline'], 'semantic')

        status, body = self.request('/api/workbench/' + jid)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)['progress']['total'], 1)

    def test_workbench_api_reviews_persists_history_and_filters_progress(self):
        self.create_pdf_source()
        code, body = self.request('/api/workbench/' + self.jid)
        self.assertEqual(code, 200, body)
        state = json.loads(body)
        self.assertEqual(state['progress']['total'], 1)
        self.assertEqual(state['revision'], 0)
        code, body = self.request('/api/workbench/' + self.jid + '/review', {
            'formula_id': 'f-1',
            'status': 'human_corrected',
            'latex': 'x^2',
            'reviewer': '审核员甲',
            'expected_revision': 0,
        })
        self.assertEqual(code, 200, body)
        saved = json.loads(body)
        self.assertEqual(saved['records'][0]['review_status'], 'human_corrected')
        self.assertEqual(saved['progress']['corrected'], 1)
        self.assertTrue(saved['exports']['stale'])
        code, body = self.request('/api/workbench/' + self.jid + '?status=human_corrected')
        filtered = json.loads(body)
        self.assertEqual([row['formula_id'] for row in filtered['records']], ['f-1'])
        code, body = self.request('/api/workbench/' + self.jid + '/undo', {
            'formula_id': 'f-1',
            'reviewer': '审核员甲',
            'expected_revision': saved['revision'],
        })
        self.assertEqual(code, 200, body)
        undone = json.loads(body)
        self.assertEqual(undone['records'][0]['review_status'], 'pending')
        self.assertEqual(undone['records'][0]['revision_history'][-1]['action'], 'undo')
        document = json.loads(self.ir.read_text(encoding='utf-8'))
        self.assertEqual(
            document['formulas'][0]['human_review']['review_status'], 'pending')

    def test_workbench_rejects_stale_revision_with_409(self):
        self.create_pdf_source()
        self.assertEqual(self.request('/api/workbench/' + self.jid)[0], 200)
        payload = {
            'formula_id': 'f-1', 'status': 'human_approved',
            'reviewer': '审核员甲', 'expected_revision': 0,
        }
        self.assertEqual(self.request('/api/workbench/' + self.jid + '/review', payload)[0], 200)
        payload.update(status='human_rejected', error_type='识别错误')
        self.assertEqual(self.request('/api/workbench/' + self.jid + '/review', payload)[0], 409)

    def test_workbench_serves_full_page_before_model_boxes(self):
        self.create_pdf_source()
        code, body = self.request('/api/workbench-page/' + self.jid + '/0')
        self.assertEqual(code, 200, body)
        self.assertEqual(body[:8], b'\x89PNG\r\n\x1a\n')
        code, body = self.request('/api/workbench/' + self.jid + '/page/0')
        self.assertEqual(code, 200, body)
        page = json.loads(body)
        self.assertFalse(page['first_pass_locked'])
        self.assertNotIn('model_formulas', page)
        page_state = json.loads(self.request('/api/workbench/' + self.jid)[1])
        code, body = self.request('/api/workbench/' + self.jid + '/page/0/review', {
            'phase': 'blind',
            'reviewer': '审核员甲',
            'expected_revision': page_state['revision'],
            'boxes': [],
            'page_fully_swept': True,
        })
        self.assertEqual(code, 200, body)
        page = json.loads(body)['page']
        self.assertEqual(page['missed_detection_tokens'], [])
        self.assertEqual(page['unmatched_model_ids'], ['f-1'])

    def test_workbench_page_comparison_records_false_detection(self):
        self.create_pdf_source()
        initial = json.loads(self.request('/api/workbench/' + self.jid)[1])
        self.assertEqual(self.request('/api/workbench/' + self.jid + '/page/0/review', {
            'phase': 'blind', 'reviewer': '审核员甲',
            'expected_revision': initial['revision'],
            'boxes': [{'token': 'blind-elsewhere', 'bbox': [200, 300, 300, 340]}],
            'page_fully_swept': True,
        })[0], 200)
        locked = json.loads(self.request('/api/workbench/' + self.jid + '/page/0')[1])
        code, body = self.request('/api/workbench/' + self.jid + '/page/0/review', {
            'phase': 'comparison', 'reviewer': '审核员甲',
            'expected_revision': locked['revision'],
            'false_detection_ids': ['f-1'],
        })
        self.assertEqual(code, 200, body)
        page = json.loads(body)['page']
        self.assertEqual(page['missed_detection_tokens'], ['blind-elsewhere'])
        self.assertEqual(page['missed_detection_count'], 1)
        self.assertEqual(page['false_detection_ids'], ['f-1'])
        self.assertEqual(page['false_detection_count'], 1)
        self.assertEqual(page['recognition_error_count'], 0)

    def test_workbench_page_comparison_accepts_model_only_true_formula(self):
        self.create_pdf_source()
        initial = json.loads(self.request('/api/workbench/' + self.jid)[1])
        self.assertEqual(self.request('/api/workbench/' + self.jid + '/page/0/review', {
            'phase': 'blind', 'reviewer': '审核员甲',
            'expected_revision': initial['revision'],
            'boxes': [{'token': 'blind-elsewhere', 'bbox': [200, 300, 300, 340]}],
            'page_fully_swept': True,
        })[0], 200)
        locked = json.loads(self.request('/api/workbench/' + self.jid + '/page/0')[1])
        code, body = self.request('/api/workbench/' + self.jid + '/page/0/review', {
            'phase': 'comparison', 'reviewer': '审核员甲',
            'expected_revision': locked['revision'],
            'accepted_unmatched_model_ids': ['f-1'],
            'false_detection_ids': [],
        })
        self.assertEqual(code, 200, body)
        page = json.loads(body)['page']
        self.assertEqual(page['accepted_unmatched_model_ids'], ['f-1'])
        self.assertEqual(page['matched_model_ids'], ['f-1'])
        self.assertEqual(page['unreviewed_model_ids'], [])
        code, body = self.request('/api/workbench/' + self.jid + '/export/json')
        self.assertEqual(code, 200, body)
        detection = json.loads(body)['detection']
        self.assertEqual(detection['matched_model_count'], 1)
        self.assertEqual(detection['false_detection_count'], 0)
        self.assertEqual(detection['missed_formula_count'], 1)
        self.assertTrue(detection['metric_ready'])
        self.assertTrue(detection['recall_ready'])

    def test_workbench_exports_csv_json_and_reports_with_source_hash(self):
        _, digest = self.create_pdf_source()
        self.request('/api/workbench/' + self.jid + '/review', {
            'formula_id': 'f-1', 'status': 'human_rejected',
            'reviewer': '审核员甲', 'error_type': '符号错误',
            'expected_revision': 0,
        })
        for kind, ctype in (
                ('json', 'application/json'), ('csv', 'text/csv'),
                ('progress', 'application/json'), ('errors', 'application/json'),
                ('corrections', 'application/json')):
            with self.subTest(kind=kind):
                code, body = self.request('/api/workbench/' + self.jid + '/export/' + kind)
                self.assertEqual(code, 200, body)
                if kind == 'csv':
                    self.assertEqual(body.decode('utf-8').splitlines()[0].split(',')[0], 'review_id')
                else:
                    value = json.loads(body)
                    self.assertEqual(value['source_sha256'], digest)

    def test_workbench_json_keeps_detection_metrics_separate(self):
        self.create_pdf_source()
        initial = json.loads(self.request('/api/workbench/' + self.jid)[1])
        self.assertEqual(self.request('/api/workbench/' + self.jid + '/page/0/review', {
            'phase': 'blind', 'reviewer': '审核员甲',
            'expected_revision': initial['revision'],
            'boxes': [{'token': 'blind-true', 'bbox': [0, 0, 10, 10]}],
            'page_fully_swept': True,
        })[0], 200)
        locked = json.loads(self.request('/api/workbench/' + self.jid + '/page/0')[1])
        self.assertEqual(self.request('/api/workbench/' + self.jid + '/page/0/review', {
            'phase': 'comparison', 'reviewer': '审核员甲',
            'expected_revision': locked['revision'],
            'false_detection_ids': [],
        })[0], 200)
        code, body = self.request('/api/workbench/' + self.jid + '/export/json')
        self.assertEqual(code, 200, body)
        value = json.loads(body)
        self.assertEqual(value['detection']['matched_model_count'], 1)
        self.assertEqual(value['detection']['missed_formula_count'], 0)
        self.assertEqual(value['detection']['false_detection_count'], 0)
        self.assertTrue(value['detection']['metric_ready'])
        self.assertNotEqual(value['datasets'], value['detection'])

    def test_workbench_data_is_isolated_between_jobs(self):
        self.create_pdf_source()
        other = 'b' * 12
        other_out = self.base / 'other.docx'
        other_out.write_bytes(b'other')
        other_assets = other_out.with_suffix('.assets')
        other_assets.mkdir()
        other_source = other_assets / 'source.pdf'
        other_source.write_bytes(b'%PDF-other')
        other_ir = other_out.with_suffix('.semantic.json')
        other_doc = json.loads(json.dumps(self.document))
        other_doc['source'] = {
            'path': str(other_source),
            'sha256': hashlib.sha256(other_source.read_bytes()).hexdigest(),
            'pages': 1,
        }
        other_ir.write_text(json.dumps(other_doc), encoding='utf-8')
        server._jobs[other] = {
            'name': 'other.pdf', 'size': 1, 'pdf': str(other_source),
            'out': str(other_out), 'semantic_path': str(other_ir),
            'pipeline': 'semantic', 'state': server.STATE_WARN, 'report': [],
        }
        self.request('/api/workbench/' + self.jid + '/review', {
            'formula_id': 'f-1', 'status': 'human_approved',
            'reviewer': '审核员甲', 'expected_revision': 0,
        })
        code, body = self.request('/api/workbench/' + other)
        self.assertEqual(code, 200, body)
        self.assertEqual(json.loads(body)['records'][0]['review_status'], 'pending')
        self.assertNotIn(str(self.base).encode(), body)

    def test_workbench_reexport_delegates_and_verifies_native_omml(self):
        self.create_pdf_source()
        server._jobs[self.jid]['semantic_path'] = str(self.ir)
        self.document['export'] = {'emitted_omml': 1}
        self.ir.write_text(json.dumps(self.document), encoding='utf-8')
        with patch.object(server, 'run_semantic_command', return_value={
                'ok': True, 'out': str(self.out), 'semantic_path': str(self.ir),
                'quality': {'counts': {'review': 0}},
                'audit': {'omath': 1}}) as run:
            code, body = self.request(
                '/api/workbench/' + self.jid + '/export-word', {})
        self.assertEqual(code, 200, body)
        args = run.call_args.args[0]
        self.assertIn('--reexport', args)

    def test_workbench_real_reexport_checks_saved_omml(self):
        self.create_pdf_source()
        self.document['blocks'] = [{'id': 'b-1', 'type': 'formula', 'formula_id': 'f-1'}]
        self.ir.write_text(json.dumps(self.document), encoding='utf-8')
        with patch.dict(server.os.environ, {'SEMANTIC_PYTHON': sys.executable}):
            code, body = self.request('/api/workbench/' + self.jid + '/export-word', {})
        self.assertEqual(code, 200, body)
        payload = json.loads(body)
        self.assertTrue(payload['verified'])
        self.assertGreaterEqual(payload['omath'], 1)
        self.assertFalse(payload['exports']['stale'])
        with ZipFile(self.out) as archive:
            self.assertIn(b'<m:oMath', archive.read('word/document.xml'))


if __name__ == '__main__':
    unittest.main()
