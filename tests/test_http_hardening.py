"""Response headers, caching, request limits and the engine's own port and log handling."""
import logging
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / 'backend'))
from auth_helper import OWNER, sign_desktop_request, sign_in
from main import AccessLogFilter, create_app


class HttpCase(unittest.TestCase):
    base = 'http://127.0.0.1:48731'

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        self.data = Path(self.folder.name) / 'data'
        self.web = Path(self.folder.name) / 'web'
        (self.web / 'assets').mkdir(parents=True)
        (self.web / 'index.html').write_text('<title>StackPad</title>' + ' ' * 2000, 'utf-8')
        (self.web / 'assets' / 'index-abc123.js').write_text('console.log("가");' * 200, 'utf-8')
        (self.web / 'assets' / 'logo.png').write_bytes(b'\x89PNG' * 500)
        self.app = create_app(self.data, self.web, control_token='tray-token')
        self.engine = self.app.state.engine
        self.addCleanup(self.engine.closed.set)
        self.client = TestClient(self.app, base_url=self.base, client=('127.0.0.1', 50000))


class ResponseTests(HttpCase):
    def test_security_headers(self):
        for path in ('/', '/api/auth', '/assets/index-abc123.js'):
            headers = self.client.get(path).headers
            policy = headers['content-security-policy']
            for rule in ("object-src 'none'", "base-uri 'none'", "form-action 'self'", "frame-ancestors 'none'", "script-src 'self'"):
                self.assertIn(rule, policy, path)
            self.assertEqual(headers['x-frame-options'], 'DENY')
            self.assertEqual(headers['x-content-type-options'], 'nosniff')

    def test_hashed_assets_are_cached_and_the_page_is_not(self):
        self.assertEqual(self.client.get('/assets/index-abc123.js').headers['cache-control'], 'public, max-age=31536000, immutable')
        self.assertEqual(self.client.get('/').headers['cache-control'], 'no-cache')
        self.assertEqual(self.client.get('/api/auth').headers['cache-control'], 'no-store')
        self.assertEqual(self.client.get('/assets/missing.js').headers['cache-control'], 'no-cache')

    def test_phones_get_compressed_files_and_never_compressed_answers(self):
        script = (self.web / 'assets' / 'index-abc123.js').read_text('utf-8')
        phone = {'X-Forwarded-For': '100.64.0.2'}
        remote = self.client.get('/assets/index-abc123.js', headers=phone)
        self.assertEqual((remote.headers['content-encoding'], remote.text), ('gzip', script))
        self.assertLess(int(remote.headers['content-length']), len(script))
        self.assertEqual(self.client.get('/', headers=phone).headers['content-encoding'], 'gzip')
        for path, headers in (('/assets/index-abc123.js', {}), ('/assets/index-abc123.js', {**phone, 'Accept-Encoding': 'identity'}),
                              ('/assets/logo.png', phone), ('/api/auth', phone)):
            self.assertNotIn('content-encoding', self.client.get(path, headers=headers).headers, path)


class RequestTests(HttpCase):
    def test_non_ascii_credentials_are_refused_without_an_error(self):
        client = TestClient(self.app, base_url=self.base, client=('127.0.0.1', 50000), raise_server_exceptions=False)
        self.assertEqual(client.get('/api/alerts', headers={'X-StackPad-Control': '가'.encode()}).status_code, 401)
        self.assertEqual(client.get('/api/auth/google/callback?state=가&code=x', follow_redirects=False).status_code, 303)

    def test_alerts_need_a_signed_request_from_the_desktop(self):
        self.assertEqual(self.client.get('/api/alerts', headers={'X-StackPad-Control': 'tray-token'}).status_code, 401)
        self.client.event_hooks['request'].append(sign_desktop_request)
        self.assertEqual(self.client.get('/api/alerts', headers={'X-StackPad-Control': 'tray-token'}).status_code, 200)

    def test_phone_catch_up_leaves_out_muted_alerts(self):
        sign_in(self.app, self.client)
        self.client.headers['Origin'] = self.base
        token = self.client.post('/api/widget/tokens', json={'name': 'Pixel'}).json()['token']
        self.engine.config['notifications'] = {'crash': False, 'unhealthy': True, 'schedule': True}
        self.engine.record_alert('p1', 'Pad', 'crashed', 'x')
        self.engine.record_alert('p1', 'Pad', 'unhealthy', 'x')
        kinds = lambda response: [alert['kind'] for alert in response.json()['alerts']]
        self.assertEqual(kinds(self.client.get('/api/alerts')), ['crashed', 'unhealthy'])
        phone = TestClient(self.app, base_url=self.base, headers={'Authorization': f'Bearer {token}'})
        self.assertEqual(kinds(phone.get('/api/alerts')), ['unhealthy'])

    def test_alert_ids_keep_growing_after_an_engine_restart(self):
        first = self.engine.record_alert('p1', 'Pad', 'crashed', 'x')['id']
        with patch('engine.time.time', return_value=first + 5.0):
            later = create_app(self.data, self.web).state.engine
            self.addCleanup(later.closed.set)
        self.assertGreater(later.record_alert('p1', 'Pad', 'crashed', 'x')['id'], first)
        self.assertLess(first, 2 ** 31)

    def test_flow_and_schedule_input_is_checked(self):
        sign_in(self.app, self.client)
        self.client.headers['Origin'] = self.base
        for body in ({'name': 'F', 'color': 'url(https://example.com/x)'}, {'name': 'F', 'pad_ids': ['x' * 65]}, {'name': 'F', 'pad_ids': ['']}):
            self.assertEqual(self.client.post('/api/scenes', json=body).status_code, 422, body)
        self.assertEqual(self.client.post('/api/schedules', json={'target_type': 'pad', 'target_id': 'x' * 65, 'action': 'start', 'time': '09:00'}).status_code, 422)
        self.assertEqual(self.client.post('/api/scenes', json={'name': 'F', 'color': '#10b981'}).status_code, 200)


class EngineProcessTests(unittest.TestCase):
    def test_access_log_keeps_changes_and_failures_without_queries(self):
        def written(method, path, status):
            record = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, '%s - "%s %s HTTP/%s" %d', ('127.0.0.1:1', method, path, '1.1', status), None)
            return record.getMessage() if AccessLogFilter().filter(record) else None

        self.assertIsNone(written('GET', '/api/services', 200))
        self.assertIsNone(written('GET', '/api/auth/google/callback?state=s&code=secret', 303))
        self.assertEqual(written('GET', '/api/auth/google/callback?state=s&code=secret', 403), '127.0.0.1:1 - "GET /api/auth/google/callback HTTP/1.1" 403')
        self.assertIn('POST /api/services/a/start', written('POST', '/api/services/a/start?takeover=true', 200))

    def test_second_engine_stops_before_replacing_the_token(self):
        with tempfile.TemporaryDirectory(prefix='stackpad-port-', dir=Path.home()) as folder, socket.socket() as taken:
            taken.bind(('127.0.0.1', 0))
            taken.listen()
            data = Path(folder)
            (data / 'control-token').write_text('running-engine', 'utf-8')
            done = subprocess.run([sys.executable, str(ROOT / 'backend' / 'main.py'), '--data-dir', folder, '--port', str(taken.getsockname()[1]), '--no-tailnet'],
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=60, env={**os.environ, 'PYTHONUTF8': '1'})
            self.assertEqual(done.returncode, 1)
            self.assertEqual((data / 'control-token').read_text('utf-8'), 'running-engine')
            self.assertFalse((data / 'config.json').exists())
            self.assertIn('already in use', next((data / 'logs').glob('engine-*.log')).read_text('utf-8'))


if __name__ == '__main__':
    unittest.main()
